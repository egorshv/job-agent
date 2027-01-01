import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from search_engine.policy import Policy
from search_engine.ports import Observation, Query, Route, Snapshot, SnapshotGone
from search_engine.ports.memory import MemoryStore
from search_engine.search import Engine
from search_engine.search.matching import listing_date
from search_engine.storage import PostgresStore
from search_engine.storage.ingest import seed

CASES = json.loads(
    (Path(__file__).parents[2] / "docs/job-search-engine/contracts/cases.json").read_text()
)
NOW = datetime(2026, 1, 1, tzinfo=UTC)
CHANNEL = {"P02": "REST", "P03": "EMAIL", "P12": "REST", "P14": "XML"}
ROUTES = {p: Route(provider_id=p, channel=c, policy_revision="v1") for p, c in CHANNEL.items()}


def publication(observation, job, provider, markets, title, freshness):
    return Observation(
        observation_id=UUID(int=int(observation)),
        job_id=UUID(int=int(job[1:])),
        route=ROUTES[provider],
        source_key=observation,
        job_title=title,
        job_market=markets,
        market_reason="fixture",
        collected_at=NOW - timedelta(hours=1),
        valid_until=NOW + timedelta(hours=int(freshness == "FRESH")),
        retain_until=NOW + timedelta(days=10),
    )


def check_replay(store, policy):
    service = Engine()
    snap = store.capture("x", tuple(ROUTES.values()), NOW, policy)
    for run in CASES["runs"]:
        query = service.normalize(run["request"])
        result = service.evaluate(query, snap)
        assert len(result.evidence) == 17
        assert [f"J{r.job_id.int}" for r in result.results] == run["jobs"]
        assert [
            f"{e.observation_id.int:02}" for e in result.evidence if e.reason == "MATCH"
        ] == run["match"]
        if run["id"] == "A":
            assert result.results[0].title_conflict and len(result.results[0].references) == 2
        replay = store.read("x", snap.snapshot_id, NOW + timedelta(hours=2), policy)
        reverse = replay.model_copy(update={"observations": tuple(reversed(replay.observations))})
        assert result == service.evaluate(query, reverse)
    with pytest.raises(SnapshotGone):
        store.read("x", snap.snapshot_id, snap.expires_at, policy)


def test_all_hypotheses_memory():
    rows = [publication(*raw) for raw in CASES["corpus"]]
    check_replay(MemoryStore(rows), Policy.synthetic("x", ROUTES.values(), NOW))


@pytest.mark.postgres
def test_all_hypotheses_postgres(engine):
    rows = [publication(*raw) for raw in reversed(CASES["corpus"])]
    policy = Policy.synthetic("x", ROUTES.values(), NOW)
    seed(engine, "x", rows, NOW, policy)
    check_replay(PostgresStore(engine), policy)


def score(*rows):
    query = Engine().normalize(
        {"market": "RU", "title_keywords": ["Backend Engineer"], "exclude_keywords": ["Junior"]}
    )
    g = Policy.synthetic("x", ROUTES.values(), NOW)
    snap = MemoryStore(rows).capture("x", tuple(ROUTES.values()), NOW, g)
    return Engine().evaluate(query, snap)


def test_a3_allow_only_actual_witness_and_recompute_conflict():
    direct = publication("1", "J1", "P03", ["RU"], "Junior Backend Engineer", "FRESH").model_copy(
        update={"authoritative": True}
    )
    mirror = publication("2", "J1", "P14", ["RU"], "Backend Engineer", "FRESH")
    result = score(direct, mirror)
    assert len(result.results) == 1
    assert result.results[0].title_conflict
    assert result.results[0].references == (mirror.observation_id,)
    assert result.evidence[0].reason == "EXCLUDED"
    assert result.evidence[0].excluded_keywords == ("junior",)
    assert result.evidence[1].matched_keywords == ("backend engineer",)
    assert not score(direct).results
    assert not score(mirror).results[0].title_conflict
    foreign = mirror.model_copy(update={"job_market": ("INTERNATIONAL",)})
    assert not score(direct, foreign).results


def test_authoritative_closure_and_deterministic_priority():
    direct = publication("2", "J1", "P03", ["RU"], "Backend Engineer", "FRESH").model_copy(
        update={"authoritative": True}
    )
    mirror = publication("1", "J1", "P14", ["RU"], "Senior Backend Engineer", "FRESH")
    assert score(direct, mirror).results[0].representative == direct.observation_id
    closed = direct.model_copy(update={"job_status": "CLOSED"})
    assert [e.reason for e in score(mirror, closed).evidence] == ["CLOSED", "CLOSED"]
    assert score(mirror, closed.model_copy(update={"authoritative": False})).results
    assert score(mirror, direct) == score(direct, mirror)


def test_precedence_of_non_text_rejections():
    stale = publication("1", "J1", "P03", [], "Backend Engineer", "STALE")
    assert score(stale).evidence[0].reason == "STALE"
    assert (
        score(stale.model_copy(update={"valid_until": None})).evidence[0].reason
        == "FRESHNESS_UNKNOWN"
    )
    with pytest.raises(ValueError, match="DUPLICATE_SNAPSHOT_MEMBER"):
        score(stale, stale)


@pytest.mark.parametrize("hours", [24, 48, 168])
def test_period_uses_snapshot_time_before_market_and_grouping(hours):
    cutoff = NOW - timedelta(hours=hours)
    dates = [None, cutoff, cutoff + timedelta(seconds=1), NOW, NOW + timedelta(seconds=1)]
    rows = tuple(
        publication(str(i), "J1", "P14", [], "Python Developer", "FRESH").model_copy(
            update={"published_at": date}
        )
        for i, date in enumerate(dates, 1)
    )
    snapshot = Snapshot(
        owner="x", as_of=NOW, expires_at=NOW + timedelta(hours=1), observations=rows
    )
    query = Query(market="ALL", title_keywords=("python",), published_within_hours=hours)
    result = Engine.evaluate(query, snapshot)
    assert [e.reason for e in result.evidence] == [
        "DATE_UNKNOWN",
        "OUTSIDE_PERIOD",
        "MATCH",
        "MATCH",
        "OUTSIDE_PERIOD",
    ]
    assert result.results[0].references == tuple(r.observation_id for r in rows[2:4])
    filtered = Engine.evaluate(query.model_copy(update={"market": "RU"}), snapshot)
    assert [e.reason for e in filtered.evidence].count("MARKET_UNKNOWN") == 2
    assert not filtered.results


@pytest.mark.parametrize(
    ("provider", "field", "kind"),
    [
        ("P16", "updated_at", "updated"),
        ("P17", "published_at", "published"),
        ("P18", "published_at", "published"),
    ],
)
def test_career_board_period_uses_source_date_only(provider, field, kind):
    cutoff = NOW - timedelta(hours=24)
    recent = cutoff + timedelta(seconds=1)
    route = Route(provider_id=provider, channel="REST", policy_revision="v1")
    rows = tuple(
        Observation(
            observation_id=UUID(int=i),
            job_id=UUID(int=i),
            route=route,
            source_key=str(i),
            job_title="Python Developer",
            job_market=(),
            market_reason="fixture",
            collected_at=NOW - timedelta(hours=1),
            valid_until=NOW + timedelta(hours=1),
            retain_until=NOW + timedelta(days=10),
            **{field: date},
        )
        for i, date in enumerate((None, cutoff, recent), 1)
    )
    assert listing_date(rows[0]) == (None, None)
    assert listing_date(rows[2]) == (kind, recent)
    snapshot = Snapshot(
        owner="x", as_of=NOW, expires_at=NOW + timedelta(hours=1), observations=rows
    )
    query = Query(market="ALL", title_keywords=("python",))
    assert len(Engine.evaluate(query, snapshot).results) == 3
    filtered = Engine.evaluate(query.model_copy(update={"published_within_hours": 24}), snapshot)
    assert [e.reason for e in filtered.evidence] == ["DATE_UNKNOWN", "OUTSIDE_PERIOD", "MATCH"]

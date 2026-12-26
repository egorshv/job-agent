import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from search_engine.ports import IngestFacts, Observation, Plan, Route, Snapshot
from search_engine.search import Engine

CASE = json.loads(
    (Path(__file__).parents[2] / "docs/job-search-engine/contracts/cases.json").read_text()
)["metrics_case"]
NOW = datetime(2026, 1, 1, tzinfo=UTC)
EMAIL = Route(provider_id="P03", channel="EMAIL", policy_revision="v1")
XML = Route(provider_id="P14", channel="XML", policy_revision="v1")
SERVICE = Engine()


def fixture(routes=(EMAIL, XML)):
    rows = {}
    for provider, key, job, markets, title, freshness in CASE["deliveries"]:
        if not title:
            continue
        route = EMAIL if provider == "P03" else XML
        if route not in routes:
            continue
        rows[provider, key] = Observation(
            route=route,
            job_id=UUID(int=ord(job)),
            source_key=key,
            job_title=title,
            job_market=markets,
            market_reason="synthetic",
            collected_at=NOW - timedelta(seconds=int(key)),
            valid_until=NOW + timedelta(hours=int(freshness == "FRESH")),
            retain_until=NOW + timedelta(days=3),
        )
    return Snapshot(
        owner="owner",
        as_of=NOW,
        expires_at=NOW + timedelta(days=3),
        routes=routes,
        observations=tuple(rows.values()),
    )


def compute(snapshot, plans=(), facts=()):
    query = SERVICE.normalize(CASE["request"])
    result = SERVICE.evaluate(query, snapshot)
    report = SERVICE.report(snapshot, result, plans, facts)
    assert sum(report["providers"].values()) == 15
    assert sum(report["reasons"].values()) == len(snapshot.observations)
    assert len(report["reasons"]) == 8
    assert json.loads(json.dumps(report)) == report
    return report


def test_metric_case_and_shared_ingests():
    attempt = uuid4()
    email = IngestFacts(
        provider_id="P03", received=4, new=3, unchanged=1, attempts=(attempt, attempt)
    )
    xml = IngestFacts(provider_id="P14", received=6, new=5, invalid=1, attempts=(uuid4(),))
    snap = fixture()
    summary = compute(snap, facts=(email, xml, email))
    assert {k: summary[k] for k in CASE["expected"]} == CASE["expected"]
    assert summary["overlap"] == 1
    assert summary["attempts"] == 2 and len(summary["ingests"]) == 2
    assert summary["age_seconds"] == {"p50": 4.5, "max": 8, "unknown": 0}
    local = compute(snap)
    assert local["unique"] == 2 and local["attempts"] == 0 and local["ingests"] == []
    assert compute(fixture((XML,)))["exclusive"] == {"P14": 1}


def test_physical_provider_and_declared_scope():
    selected = Plan(
        provider_id="P03", route=EMAIL, selected=True, reason="LOCAL", coverage="DECLARED_SCOPE"
    )
    mirror = Plan(
        provider_id="P15", route=EMAIL, reason="SHARED_ROUTE", warnings=("MIRROR_IS_PARTIAL",)
    )
    summary = compute(fixture((EMAIL,)), (selected, mirror))
    assert (summary["status"], summary["coverage"]) == ("COMPLETED", "DECLARED_SCOPE")
    assert summary["providers"] == {"skipped": 14, "success": 1, "failed": 0, "degraded": 0}
    assert summary["outcomes"]["P15"] == "skipped"
    assert summary["exclusive"] == {"P03": 2}


def test_failures_blocking_and_legitimate_zero():
    refresh = Plan(provider_id="P14", route=XML, selected=True, reason="REFRESH")
    empty = fixture(())
    assert compute(empty)["status"] == "BLOCKED"
    assert compute(empty)["age_seconds"] == {"p50": None, "max": None, "unknown": 0}
    failed = IngestFacts(provider_id="P14", status="FAILED", warnings=("TIMEOUT",))
    assert compute(empty, (refresh,), (failed,))["status"] == "FAILED"
    ok = compute(empty, (refresh,), (IngestFacts(provider_id="P14"),))
    assert ok["status"] == "COMPLETED" and ok["unique"] == 0
    partial = compute(fixture((XML,)), (refresh,), (failed,))
    assert partial["status"] == "PARTIAL" and partial["outcomes"]["P14"] == "degraded"
    assert partial["warnings"] == ["TIMEOUT"]
    assert compute(empty, (refresh,))["warnings"] == ["REFRESH_UNCONFIRMED"]


def test_stale_only_and_future_clock():
    snapshot = fixture((EMAIL,))
    row = snapshot.observations[0]
    for update, warning in [
        ({"valid_until": NOW}, "STALE_ONLY"),
        ({"collected_at": NOW + timedelta(seconds=1)}, "FUTURE_OBSERVATION"),
    ]:
        snap = snapshot.model_copy(update={"observations": (row.model_copy(update=update),)})
        summary = compute(snap)
        assert summary["warnings"] == [warning] and summary["unique"] == 0


def test_bad_ingest_facts_cannot_distort_metrics():
    item = IngestFacts(provider_id="P03")
    with pytest.raises(ValueError, match="CONFLICTING_INGEST"):
        compute(fixture(), facts=(item, item.model_copy(update={"status": "FAILED"})))
    with pytest.raises(ValueError, match="INCONSISTENT_INGEST"):
        compute(fixture(), facts=(item.model_copy(update={"received": 1}),))

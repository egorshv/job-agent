"""QA-04. Consumer contract, live permissions and physical ingestion accounting."""

import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa

from search_engine.policy import Grant, Policy
from search_engine.ports.schema import PAGE
from search_engine.providers import Availability, Registry, Subscription
from search_engine.storage import tables as t
from search_engine.storage.ingest import Page, commit_page, route_id, seed
from search_engine.storage.lifecycle import purge, revoke
from search_engine.worker.queue import claim, enqueue

pytestmark = pytest.mark.postgres


def complete(day, name):
    location = day.submit(day.runs[name]["request"], **{"X-Corpus-Snapshot": day.snapshot})
    assert day.service.work_once()
    return location


def retrieve(day, location, cursor=None, expected=200):
    response = day.client.get(
        location + "/results",
        headers=day.recipient,
        params={} if cursor is None else {"cursor": cursor},
    )
    assert response.status_code == expected, response.text
    assert "no-store" in response.headers["cache-control"]
    result = response.json()
    if expected == 200:
        PAGE.validate(result)
        assert result["search_run_id"] == location.rsplit("/", 1)[1]
    else:
        assert set(result) == {"code", "path"}
    return result


def test_control_day_as_recipient(corpus):
    day = corpus
    for name, case in day.runs.items():
        path = complete(day, name)
        assert day.client.get(path + "/results").status_code == 403
        cursor = None
        items = []
        reports = []
        for _ in range(3):  # At most five jobs, with page_size=2
            page = retrieve(day, path, cursor)
            assert page == retrieve(day, path, cursor)
            assert page["snapshot_id"] == day.snapshot
            assert page["market"] == case["request"]["market"]
            reports.append(page["report"])
            items.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
            assert len(page["items"]) == 2
        assert cursor is None
        assert all(r == reports[0] for r in reports)
        assert [UUID(item["job_id"]) for item in items] == sorted(
            day.job_id(k) for k in case["jobs"]
        )
        assert len(items) == reports[0]["unique_deliverable"]
        links = set()
        providers = set()
        for item in items:
            assert case["request"]["market"] in item["job_market"]
            assert datetime.fromisoformat(item["valid_until"]) > day.now
            assert "application_url" not in item and "job_description" not in item
            refs = {s["reference"]: s for s in item["sources"]}
            assert item["match"]["matching_source_reference"] in refs
            for ref, source in refs.items():
                providers.add(source["provider_id"])
                links.add(ref)
                if source["provider_id"] == "P12":
                    assert item["usage"]["visible_attribution"]
                    row = next(r for r in day.rows.values() if str(r.observation_id) == ref)
                    assert source["attribution_url"] == row.attribution_url
        assert providers == set(reports[0]["sources"])
        assert links == {str(day.rows[i].observation_id) for i in case["match"]}
    assert not day.service.ingestion.calls


def test_cursor_is_bound_to_run_permissions_and_time(corpus):
    day = corpus
    first, other = complete(day, "B"), complete(day, "B")
    cursor = retrieve(day, first)["next_cursor"]
    assert cursor
    retrieve(day, other, cursor, 409)
    day.policy.revoke(day.owner, day.routes["P12"], "deliver")
    retrieve(day, first, cursor, 409)
    smaller = retrieve(day, first)
    assert smaller["report"]["sources"] == ["P02", "P14"]
    assert {UUID(i["job_id"]) for i in smaller["items"]} == {day.job_id(k) for k in ("J4", "J9")}
    assert smaller["report"]["unique_deliverable"] == 2
    assert "P12" not in json.dumps(smaller)
    day.now += timedelta(hours=4)
    empty = retrieve(day, first)
    assert empty["items"] == [] and empty["report"]["unique_deliverable"] == 0
    assert empty["report"]["sources"] == [] and empty["next_cursor"] is None
    day.now += timedelta(days=7)
    retrieve(day, first, expected=410)


def marker_absent(engine, marker):
    with engine.connect() as conn:
        for table in t.metadata.sorted_tables:
            query = sa.select(sa.func.to_jsonb(table.table_valued()).cast(sa.Text)).select_from(
                table
            )
            assert all(marker not in value for value in conn.scalars(query)), table.name


def test_no_forbidden_marker_in_storage_logs_or_delivery(day, caplog):
    caplog.set_level(logging.INFO)
    hidden = "ZZ_RESTRICTED_RECORD"
    forbidden = "QA_REJECTED_BEFORE_STORE"
    row = day.observation("redacted", "paired", "P12", ["RU"], "Python Developer " + hidden)
    other = day.observation("visible", "paired", "P14", ["RU"], "Platform Engineer")
    blocked_policy = Policy(
        [
            Grant(
                owner=day.owner,
                route=other.route,
                operation=op,
                operator="local",
                territory="local",
                purpose="LOCAL_SEARCH",
                basis="synthetic-v1",
                verdict="ALLOW",
                start=day.now,
                end=day.now + timedelta(hours=1),
            )
            for op in ("store", "process")
        ]
    )
    with pytest.raises(PermissionError, match="FIELD_DENIED"):
        rejected = other.model_copy(update={"job_description": forbidden})
        seed(day.engine, day.owner, [rejected], day.now, blocked_policy)
    day.load([row, other])
    day.snapshot = day.capture()
    day.policy.revoke(day.owner, row.route, "deliver")
    location = complete(day, "A")
    state = day.status(location)
    assert state["report"]["unique"] == 1
    assert hidden not in json.dumps(state)
    page = retrieve(day, location)
    assert page["report"]["unique_deliverable"] == 0
    assert page["items"] == [] and page["report"]["sources"] == [] and page["next_cursor"] is None
    for marker in (hidden, "P12", str(row.observation_id), str(row.job_id)):
        assert marker not in json.dumps(page)
    marker_absent(day.engine, forbidden)
    with day.engine.begin() as conn:
        revoke(conn, day.owner, row.route, day.now)
        assert purge(conn, day.owner, day.now)["observation"] == 1
    retrieve(day, location, expected=410)
    marker_absent(day.engine, hidden)
    for marker in (hidden, forbidden):
        assert marker not in caplog.text and marker not in repr(day.policy.audit)


class MeasuredBatch:
    """Map the independent metrics_case, preserving real PostgreSQL page facts."""

    def __init__(self, day):
        self.day = day
        self.calls = 0

    def refresh(self, owner, plans, at, policy):
        self.calls += 1
        by_route = defaultdict(list)
        invalid = defaultdict(list)
        for provider, key, job, markets, title, freshness in self.day.cases["metrics_case"][
            "deliveries"
        ]:
            if not title:
                invalid[provider].append("NO_TITLE")
            else:
                by_route[provider].append(
                    self.day.observation(key, job, provider, markets, title, freshness)
                )
        results = []
        for plan in plans:
            provider = plan.provider_id
            page = Page(
                route=plan.route,
                scope="local",
                account_ref="qa",
                delivery_key="batch",
                items=tuple(by_route[provider]),
                rejected=tuple(invalid[provider]),
            )
            with self.day.engine.begin() as conn:
                enqueue(conn, owner, "ingest", provider, {"route_id": route_id(plan.route)}, at)
                lease = claim(conn, "ingest", at, owner=owner)
                results.append(commit_page(conn, lease, page, at, policy))
        return tuple(results)


def test_metrics_and_partial_subscription_through_public_api(day):
    case = day.cases["metrics_case"]
    email, xml = day.routes["P03"], day.routes["P14"]
    limited = Subscription(
        subscription_id="qa",
        revision="1",
        verified_at=day.now,
        market_scope=frozenset({"RU"}),
        expressions=("backend engineer",),
        semantics="TITLE_OR",
        extra_constraints=("unverified",),
    )
    day.service.registry = Registry.synthetic(
        [email, xml],
        subscriptions={email: limited},
        availability={r: Availability(verified_markets=frozenset({"RU"})) for r in (email, xml)},
    )
    day.service.ingestion = MeasuredBatch(day)
    first = day.submit(case["request"], **{"X-Refresh-Mode": "fresh"})
    assert day.service.work_once()
    report = day.status(first)["report"]
    assert {k: report[k] for k in case["expected"]} == case["expected"]
    assert report["coverage"] == "LIMITED" and "PARTIAL_SCOPE" in report["warnings"]
    assert report["providers"]["success"] == 2 and report["overlap"] == 1
    items = retrieve(day, first)
    assert items["report"]["unique_deliverable"] == 2
    assert sorted(len(i["sources"]) for i in items["items"]) == [1, 2]
    repeat = day.submit(case["request"], **{"X-Corpus-Snapshot": report["snapshot_id"]})
    assert day.service.work_once()
    replay = day.status(repeat)["report"]
    assert day.service.ingestion.calls == 1
    assert replay["received"] == replay["attempts"] == 0 and replay["ingests"] == []
    assert replay["reasons"] == report["reasons"]
    assert retrieve(day, repeat)["items"] == items["items"]


def test_durable_revocation_while_projecting(corpus, monkeypatch):
    day = corpus
    path = complete(day, "C")
    evaluate = day.service.search.evaluate

    def revoke_during_read(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        with day.engine.begin() as conn:
            revoke(conn, day.owner, day.routes["P12"], day.now)
        return result

    monkeypatch.setattr(day.service.search, "evaluate", revoke_during_read)
    response = day.client.get(path + "/results", headers=day.recipient)
    assert response.status_code in (409, 410)
    assert "items" not in response.json()


def test_projection_drops_hidden_title_conflict_and_tracking_url(day):
    visible = day.rows["02"].model_copy(
        update={"source_url": "https://example.org/public?session=TRACKING_STRING"}
    )
    day.load([day.rows["01"], visible])
    day.snapshot = day.capture()
    location = complete(day, "A")
    day.policy.revoke(day.owner, day.routes["P03"], "deliver")
    projection = retrieve(day, location)
    assert projection["report"]["sources"] == ["P14"]
    (item,) = projection["items"]
    assert item["job_title"] == visible.job_title
    assert item["match"].get("title_conflict", False) is False
    assert item["match"]["matched_keywords"] == ["python developer"]
    (source,) = item["sources"]
    assert source["reference"] == str(visible.observation_id)
    assert "source_url" not in source
    for value in ("P03", str(day.rows["01"].observation_id), "TRACKING_STRING"):
        assert value not in json.dumps(projection)


def test_missing_attribution_excludes_p12_even_on_a_matching_title(day):
    day.load([day.rows["04"].model_copy(update={"attribution_url": None})])
    day.snapshot = day.capture()
    path = complete(day, "B")
    assert day.status(path)["report"]["unique"] == 1
    page = retrieve(day, path)
    assert page["items"] == [] and page["report"]["unique_deliverable"] == 0
    assert "P12" not in json.dumps(page)

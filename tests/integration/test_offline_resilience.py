"""QA-05, INT-04. Local P12 transport, real queue, DB scheduler and service restarts."""

from collections import deque
from datetime import timedelta

import httpx
import pytest
import sqlalchemy as sa

from search_engine.bootstrap import Service
from search_engine.bootstrap.himalayas import LiveSearch
from search_engine.bootstrap.permits import Permits
from search_engine.policy import BASE_FIELDS, OPTIONAL, Grant
from search_engine.providers import Registry
from search_engine.storage import tables as t
from search_engine.worker.scheduler import Scheduler

pytestmark = pytest.mark.postgres
INTERVAL = timedelta(hours=4)
GUID = "https://himalayas.app/companies/example/jobs/example"
Q = {"market": "INTERNATIONAL", "title_keywords": ["Backend"]}


def mocked_worker(day, replies):
    """Build a new worker per poll, with no production credentials or external I/O."""
    route = day.routes["P12"]
    permits = Permits(
        operator="test",
        territory="test",
        per_minute=10,
        per_day=40,
        pages=3,
        grants=tuple(
            Grant(
                owner=day.owner,
                route=route,
                operation=op,
                operator="test",
                territory="test",
                purpose="LOCAL_SEARCH",
                basis="offline-mock",
                verdict="ALLOW",
                start=day.now,
                end=day.now + timedelta(days=2),
                fields=BASE_FIELDS | OPTIONAL,
            )
            for op in ("fetch", "store", "process", "search")
        ),
    )

    def mock(request):
        assert request.url.host == "himalayas.app" and request.method == "GET"
        assert "authorization" not in request.headers
        response = replies.popleft()
        if isinstance(response, int):
            return httpx.Response(response)
        return httpx.Response(200, json=response)

    return Service(
        day.engine,
        policy=permits.policy(),
        credentials=day.service.credentials,
        registry=Registry.authorized(route),
        clock=lambda: day.now,
        ingestion=LiveSearch(
            day.engine, permits, lambda: day.now, transport=httpx.MockTransport(mock)
        ),
    )


def poll(day, responses, query=Q):
    replies = deque(responses)
    location = day.submit(query, **{"X-Refresh-Mode": "fresh"})
    worker = mocked_worker(day, replies)
    assert worker.work_once()
    assert not replies and not worker.work_once()
    return location, day.status(location)["report"]


def test_signals_survive_restarts_then_clear_on_valid_zero(day):
    for index, expected in enumerate(
        [(), ("MISSED_CYCLES",), ("MISSED_CYCLES", "SCHEMA_ERRORS"), ()]
    ):
        invalid = index < 3
        _, report = poll(day, [{"jobs": "bad" if invalid else []}])
        assert report["status"] == ("FAILED" if invalid else "COMPLETED")
        assert report["unique"] == 0
        assert report["attempts"] == 1
        assert ("SCHEMA_ERROR" in report["warnings"]) == invalid
        with day.engine.connect() as conn:
            state = conn.execute(sa.select(t.schedule)).one()
            assert state.missed == state.schema_errors == (index + 1 if invalid else 0)
            assert state.active_id is None
            count = conn.scalar(sa.select(sa.func.count()).select_from(t.checkpoint))
            assert count == (0 if invalid else 1)
        scheduler = Scheduler(day.engine, day.policy, lambda: day.now)
        assert (
            scheduler.signals(day.owner, day.routes["P12"], state.account_ref, state.scope)
            == expected
        )
        day.now += INTERVAL
        day.renew_token()


def test_expired_status_and_closure_across_search_scopes(day):
    card = {
        "guid": GUID,
        "applicationLink": GUID + "?utm_source=api",
        "title": "Backend Engineer",
        "companyName": "QA example",
        "locationRestrictions": [],
        "pubDate": int(day.now.timestamp()) - 60,
        "expiryDate": int((day.now + timedelta(days=2)).timestamp()),
    }
    active, first = poll(day, [{"jobs": [card]}, {"jobs": [card]}, {"jobs": []}, {"job": card}])
    assert first["received"] == 2
    assert first["unique"] == first["new"] == first["unchanged"] == 1
    assert first["attempts"] == 4
    with day.engine.connect() as conn:
        body = conn.scalar(sa.select(t.observation.c.body))
        assert body["application_url"] == card["applicationLink"]
        assert body["source_key"] == GUID and body["attribution_url"] == "https://himalayas.app"
    day.now += timedelta(minutes=15)
    stale = day.submit(Q, **{"X-Refresh-Mode": "local"})
    worker = mocked_worker(day, deque())
    assert worker.work_once()
    stale_report = day.status(stale)["report"]
    assert stale_report["unique"] == 0 and stale_report["STALE"] == 1
    # A 410 received through another phrase must invalidate the original listing.
    _, later = poll(
        day, [{"jobs": [card]}, {"jobs": []}, 410], Q | {"title_keywords": ["Engineer"]}
    )
    assert later["unique"] == 0 and later["CLOSED"] == 1
    assert day.client.get(active).status_code == day.client.get(stale).status_code == 410
    with day.engine.connect() as conn:
        marker = conn.execute(sa.select(t.observation.c.body)).scalar_one()
        assert marker["job_status"] == "CLOSED"
        assert marker["application_url"] is None and marker["company_name"] is None
        assert marker["job_title"] == "[CLOSED]"

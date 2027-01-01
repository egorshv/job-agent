"""Complete pilot wiring, only through a mock origin and a private PostgreSQL schema."""

import json
from datetime import UTC, datetime, timedelta
from secrets import token_bytes, token_urlsafe

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from search_engine.api import create_app
from search_engine.bootstrap import Service
from search_engine.bootstrap.access import Credentials, set_password
from search_engine.bootstrap.himalayas import LiveSearch
from search_engine.bootstrap.permits import Permits
from search_engine.policy import BASE_FIELDS, OPTIONAL, Grant
from search_engine.ports import Route
from search_engine.probe import probe
from search_engine.providers import Registry
from search_engine.storage import tables as t

ROUTE = Route(provider_id="P12", channel="REST", policy_revision="fixture")
LINK = "https://himalayas.app/companies/example/jobs/demo"
Q = {"market": "INTERNATIONAL", "title_keywords": ["Python"]}


def card(at):
    return {
        "guid": LINK,
        "title": "Python Developer",
        "companyName": "Example",
        "applicationLink": LINK + "?utm_source=api",
        "locationRestrictions": [],
        "expiryDate": int((at + timedelta(days=2)).timestamp()),
        "pubDate": int(at.timestamp()),
    }


def permits(at, fields=BASE_FIELDS | OPTIONAL):
    return Permits(
        operator="example",
        territory="test",
        per_minute=5,
        per_day=10,
        pages=2,
        grants=tuple(
            Grant(
                owner="local",
                operator="example",
                territory="test",
                operation=op,
                purpose="LOCAL_SEARCH",
                basis="mock-local-only",
                verdict="ALLOW",
                route=ROUTE,
                start=at,
                end=at + timedelta(days=1),
                fields=fields,
            )
            for op in ("fetch", "store", "process", "search")
        ),
    )


def test_probe_never_uses_credentials_or_follows_links():
    hits = []

    def answer(request):
        hits.append(request)
        return httpx.Response(200, json={"jobs": [card(datetime.now(UTC))]})

    data = probe(transport=httpx.MockTransport(answer))
    assert data["mapped"] == data["attempts"] == data["international"] == len(hits) == 1
    assert "authorization" not in hits[0].headers and LINK not in json.dumps(data)


@pytest.mark.postgres
def test_authorized_api_ingests_status_and_caches(engine):
    at = datetime.now(UTC)
    scope = permits(at)
    auth = Credentials(token_bytes(32))
    token = auth.issue(set_password(engine, "local", token_urlsafe(), at), at).access_token
    calls = []

    def answer(request):
        assert request.url.host == "himalayas.app"
        calls.append(request.url.path)
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200, json={"jobs": [card(at)] if request.url.params["page"] == "1" else []}
            )
        return httpx.Response(200, json={"job": card(at)})

    service = Service(
        engine,
        credentials=auth,
        registry=Registry.authorized(ROUTE),
        policy=scope.policy(),
        clock=lambda: at,
        ingestion=LiveSearch(engine, scope, lambda: at, transport=httpx.MockTransport(answer)),
    )
    with TestClient(create_app(service), headers={"Authorization": f"Bearer {token}"}) as client:
        for index, mode in enumerate(("auto", "fresh", "local")):
            post = client.post("/v1/search-runs", json=Q, headers={"X-Refresh-Mode": mode})
            assert post.status_code == 202 and service.work_once()
            run = client.get(post.headers["location"]).json()
            assert run["report"]["unique"] == 1, run
            assert run["report"]["attempts"] == (3 if not index else 0)
    assert len(calls) == 3
    with engine.connect() as conn:
        obs = conn.scalar(sa.select(t.observation.c.body))
        assert obs["application_url"] == LINK + "?utm_source=api"
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.ingest_run)) == 1


@pytest.mark.postgres
def test_location_filter_survives_snapshot_replay_without_country_names(engine):
    at = datetime.now(UTC)
    scope = permits(at, (BASE_FIELDS | OPTIONAL) - {"location_requirements"})
    restricted = card(at) | {"locationRestrictions": ["India"]}
    replies = iter([{"jobs": [restricted]}, {"jobs": []}, {"job": restricted}])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=next(replies)))
    service = Service(
        engine,
        credentials=None,
        registry=Registry.authorized(ROUTE),
        policy=scope.policy(),
        clock=lambda: at,
        ingestion=LiveSearch(engine, scope, lambda: at, transport=transport),
    )
    snapshot_id = None
    for _ in range(2):
        run = service.submit("local", Q, snapshot_id=snapshot_id)
        assert service.work_once()
        result = service.get("local", run.search_run_id)
        assert result.report["reasons"]["LOCATION_RESTRICTED"] == 1
        assert result.report["unique"] == 0
        snapshot_id = result.snapshot_id
    with engine.connect() as conn:
        body = conn.scalar(sa.select(t.observation.c.body))
        assert body["eligible_scope"] == "LIST"
        assert body["location_requirements"] is None

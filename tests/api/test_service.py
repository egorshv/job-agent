from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import UUID

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from search_engine.api import create_app
from search_engine.bootstrap import Service
from search_engine.bootstrap.access import Credentials, Principal
from search_engine.policy import Policy
from search_engine.ports import Observation, Route
from search_engine.providers import Registry
from search_engine.providers.synthetic import SyntheticIngestion
from search_engine.storage import tables as t
from search_engine.storage.ingest import seed

pytestmark = pytest.mark.postgres
AT = datetime(2026, 12, 26, tzinfo=UTC)
ROUTE = Route(provider_id="P14", channel="XML", policy_revision="1")
Q = {"market": "RU", "title_keywords": ["Python"]}


def token_headers(value):
    return {"Authorization": f"Bearer {value}"}


@pytest.fixture
def client_service(engine):
    op, other, down = token_urlsafe(), token_urlsafe(), token_urlsafe()
    policy = Policy.synthetic("u", [ROUTE], AT)
    row = Observation(
        route=ROUTE,
        source_key="1",
        job_title="Python developer",
        job_market=("RU",),
        market_reason="Explicit",
        collected_at=AT,
        retain_until=AT + timedelta(days=8),
        valid_until=AT + timedelta(hours=12),
    )
    seed(engine, "u", [row], AT, policy)
    auth = Credentials(
        {
            op: Principal("u", "operator"),
            other: Principal("v", "operator"),
            down: Principal("u", "downstream", "agent"),
        }
    )
    service = Service(
        engine,
        credentials=auth,
        registry=Registry.synthetic((ROUTE,)),
        policy=policy,
        clock=lambda: AT,
        ingestion=SyntheticIngestion(),
        cursor_secret=b"z" * 32,
    )
    with TestClient(create_app(service), headers=token_headers(op)) as client:
        yield client, service, other, down


def test_post_then_read(client_service, engine):
    c, s, other, down = client_service
    assert len(c.get("/v1/providers").json()) == 15
    assert c.get("/v1/providers", headers=token_headers("bad")).status_code == 401
    assert c.get("/v1/providers", headers=token_headers(down)).status_code == 403
    url = "/v1/search-runs"
    headers = {"Idempotency-Key": "once", "X-Refresh-Mode": "local"}
    first = c.post(url, json=Q, headers=headers)
    assert first.status_code == 202, first.text
    link = first.headers["location"]
    assert c.get(link, headers=token_headers(other)).status_code == 404
    assert c.get(link + "/results", headers=token_headers(down)).status_code == 409
    assert c.post(url, json=Q, headers=headers).json() == first.json()
    assert c.post(url, json=Q, headers={"Idempotency-Key": "once"}).status_code == 409
    assert s.work_once() and not s.work_once()
    run = c.get(link).json()
    assert run["status"] == "COMPLETED" and run["report"]["unique"] == 1
    assert not s.ingestion.calls
    snap = {"X-Corpus-Snapshot": run["snapshot_id"]}
    assert c.post(url, json=Q, headers=headers | snap).status_code == 409
    assert c.post(url, json=Q, headers=snap | {"X-Refresh-Mode": "fresh"}).status_code == 422
    again = c.post(url, json=Q, headers=snap)
    assert again.headers["location"] != link
    assert s.work_once() and not s.ingestion.calls
    for mode in ("auto", "fresh"):
        response = c.post(url, json=Q, headers={"X-Refresh-Mode": mode})
        assert s.work_once()
        assert c.get(response.headers["location"]).json()["report"]["unique"] == 1
    assert len(s.ingestion.calls) == 2
    with engine.connect() as conn:
        assert len(conn.execute(sa.select(t.search_result)).all()) == 4
        assert conn.scalar(
            sa.select(t.search_run.c.snapshot_id).filter_by(
                search_run_id=UUID(first.json()["search_run_id"])
            )
        ) == UUID(run["snapshot_id"])


def test_user_is_derived_from_operator_and_reused(client_service, engine):
    client, _, other, down = client_service
    url = "/v1/search-runs"
    assert client.post(url, json=Q, headers=token_headers(down)).status_code == 403
    assert client.post(url, json=Q | {"owner": "v"}).status_code == 422
    assert client.post(url, json=Q | {"user_id": str(UUID(int=1))}).status_code == 422
    with engine.connect() as conn:
        assert not conn.scalar(sa.select(t.app_user.c.user_id))

    for headers in ({}, {}, token_headers(other)):
        response = client.post(url, json=Q, headers=headers)
        assert response.status_code == 202
        assert "user_id" not in response.json()
    with engine.connect() as conn:
        counts = conn.execute(
            sa.select(t.app_user.c.owner, t.app_user.c.user_id, sa.func.count())
            .join(t.search_run)
            .group_by(t.app_user.c.owner, t.app_user.c.user_id)
        ).all()
        assert {owner: count for owner, _, count in counts} == {"u": 2, "v": 1}
        assert len({user_id for _, user_id, _ in counts}) == 2


def test_failed_enqueue_rolls_back_first_user(client_service, engine, monkeypatch):
    def fail(*args):
        raise sa.exc.SQLAlchemyError()

    client, *_ = client_service
    monkeypatch.setattr("search_engine.bootstrap.enqueue", fail)
    assert client.post("/v1/search-runs", json=Q).status_code == 503
    with engine.connect() as conn:
        assert not conn.scalar(sa.select(t.app_user.c.user_id))
        assert not conn.scalar(sa.select(t.search_run.c.search_run_id))


def test_bad_input_no_writes(client_service, engine):
    c, s, *_ = client_service
    url = "/v1/search-runs"
    assert c.post(url, content=b"[").status_code == 400
    assert c.post(url, content=b'{"market":"RU","market":"RU"}').status_code == 400
    assert c.post(url, content=b" " * 65537).status_code == 413
    for payload in [
        Q | {"salary": 3},
        Q | {"exclude_keywords": ["Python"]},
        Q | {"title_keywords": [123]},
        [],
        None,
    ]:
        assert (
            c.post(url, content=b"null" if payload is None else None, json=payload).status_code
            == 422
        )
    assert not s.work_once()
    with engine.connect() as conn:
        assert not conn.scalar(sa.select(sa.func.count()).select_from(t.search_run))
        assert not conn.scalar(sa.select(t.app_user.c.user_id))


def test_delivery_rechecks_live_grant(client_service):
    c, s, _, down = client_service
    first = c.post("/v1/search-runs", json=Q, headers={"X-Refresh-Mode": "local"})
    assert s.work_once()
    url = first.headers["location"] + "/results"
    assert c.get(url).status_code == 403
    response = c.get(url, headers=token_headers(down))
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["report"]["unique_deliverable"] == 1 and len(data["items"]) == 1
    assert "normalized" not in data and "plans" not in data["report"]
    assert c.get(url + "?cursor=fake", headers=token_headers(down)).status_code == 409
    s.policy.revoke("u", ROUTE, "deliver")
    after = c.get(url, headers=token_headers(down)).json()
    assert after["report"]["sources"] == [] and after["items"] == []
    assert after["next_cursor"] is None


def test_bulk_evidence_keeps_every_rejection(client_service, engine):
    c, s, _, _ = client_service
    rows = [
        Observation(
            route=ROUTE,
            source_key=f"bulk-{i}",
            job_title=f"Other {i}",
            job_market=("RU",),
            market_reason="Explicit",
            collected_at=AT,
            retain_until=AT + timedelta(days=8),
            valid_until=AT + timedelta(hours=12),
        )
        for i in range(512)
    ]
    seed(engine, "u", rows, AT, s.policy)
    start = c.post("/v1/search-runs", json=Q, headers={"X-Refresh-Mode": "local"})
    assert s.work_once()
    run = c.get(start.headers["location"]).json()
    assert run["report"]["NO_INCLUDE"] == 512 and run["report"]["MATCH"] == 1
    with engine.connect() as conn:
        saved = conn.execute(sa.select(t.match_evidence)).all()
    assert {e.observation_id for e in saved if e.reason == "NO_INCLUDE"} == {
        r.observation_id for r in rows
    }
    assert [r.matched_keywords for r in saved if r.reason == "MATCH"] == [["python"]]

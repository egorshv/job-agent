from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from search_engine.policy import Policy
from search_engine.ports import Observation, Route
from search_engine.storage import tables as t
from search_engine.storage.ingest import Conflict, Page, accept_event, commit_page, seed
from search_engine.worker.queue import LeaseLost, claim, enqueue, finish, retry

pytestmark = pytest.mark.postgres
AT = datetime(2026, 1, 1, tzinfo=UTC)
ROUTE = Route(provider_id="P14", channel="XML", policy_revision="1")


def row(key="row", title="Developer", at=AT, **fields):
    return Observation(
        route=ROUTE,
        source_key=key,
        job_title=title,
        job_market=("RU",),
        market_reason="synthetic",
        collected_at=at,
        valid_until=at + timedelta(days=1),
        retain_until=at + timedelta(days=40),
        **fields,
    )


def page(delivery_key, items, **kwargs):
    return Page(
        route=ROUTE,
        delivery_key=delivery_key,
        items=items,
        account_ref="a",
        scope="local",
        **kwargs,
    )


def lease_for(engine, work_key="file"):
    with engine.begin() as conn:
        enqueue(conn, "x", "ingest", work_key, {}, AT)
        return claim(conn, "ingest", AT)


def test_two_workers_epoch_and_retry(engine):
    with engine.begin() as conn:
        task_id = enqueue(conn, "x", "ingest", "same", {}, AT)
        assert enqueue(conn, "x", "ingest", "same", {}, AT) == task_id
    with engine.begin() as a:
        first = claim(a, "ingest", AT)
        with engine.begin() as b:
            assert claim(b, "ingest", AT) is None
    with engine.begin() as conn:
        assert claim(conn, "ingest", AT) is None
        next_lease = claim(conn, "ingest", first.until)
    with pytest.raises(LeaseLost), engine.begin() as conn:
        finish(conn, first, AT)
    with engine.begin() as conn:
        retry(conn, next_lease, first.until, next_lease.until)
        assert claim(conn, "ingest", first.until) is None
        final = claim(conn, "ingest", next_lease.until)
        assert final.epoch == 3
        finish(conn, final, next_lease.until)
        assert claim(conn, "ingest", final.until) is None


def test_atomic_checkpoint_and_delivery_replay(engine):
    policy = Policy.synthetic("x", [ROUTE], AT)
    lease = lease_for(engine)
    p = page("1", [row()], cursor="next", rejected=["NO_LOCATOR"])
    with pytest.raises(LeaseLost), engine.begin() as conn:
        commit_page(conn, lease, p, AT, policy, clock=lambda: lease.until)
    with engine.begin() as conn:
        for table in (t.observation, t.job, t.page_receipt, t.checkpoint):
            assert not conn.scalar(sa.select(sa.func.count()).select_from(table))
        facts = commit_page(conn, lease, p, AT, policy)
        assert (facts.invalid, facts.new) == (1, 1)
    replay = lease_for(engine)
    with engine.begin() as conn:
        assert commit_page(conn, replay, p, AT, policy) == facts
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.observation)) == 1
        assert conn.execute(sa.select(t.checkpoint.c.revision, t.checkpoint.c.cursor)).one() == (
            1,
            "next",
        )
    stale = lease_for(engine)
    with pytest.raises(Conflict, match="CHECKPOINT_CHANGED"), engine.begin() as conn:
        commit_page(conn, stale, page("2", [row()]), AT, policy)
    with pytest.raises(Conflict, match="PAGE_CONTENT_CHANGED"), engine.begin() as conn:
        commit_page(conn, stale, page("1", [row(title="changed")]), AT, policy)


def test_event_replay_and_revocation(engine):
    policy = Policy.synthetic("x", [ROUTE], AT)
    args = ("x", ROUTE, "a", "event")
    with engine.begin() as conn:
        task_id = accept_event(conn, *args, "digest", AT)
        assert accept_event(conn, *args, "digest", AT) == task_id
        lease = claim(conn, "ingest", AT)
    with pytest.raises(Conflict), engine.begin() as conn:
        accept_event(conn, *args, "other", AT)

    def revoke():
        policy.revoke("x", ROUTE, "store")
        return AT

    with pytest.raises(PermissionError), engine.begin() as conn:
        commit_page(conn, lease, page("1", [row()]), AT, policy, clock=revoke)
    with engine.begin() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.checkpoint)) == 0


def test_versions_and_conflicting_keys(engine):
    policy = Policy.synthetic("x", [ROUTE], AT)
    for i, title in enumerate(["A", "B", "A", "A"]):
        at = AT + timedelta(seconds=i)
        (facts,) = seed(
            engine, "x", [row(title=title, at=at, identity_keys=(("ats", "A"),))], at, policy
        )
        assert facts.received == 1
        assert (facts.new, facts.updated, facts.unchanged) == (
            int(i == 0),
            int(0 < i < 3),
            int(i == 3),
        )
    evidence = row(key="mirror", identity_keys=(("ats", "A"), ("url", "X")))
    seeding_time = AT + timedelta(minutes=1)
    seed(engine, "x", [evidence], seeding_time, policy)
    conflict = row(key="other", identity_keys=(("ats", "B"), ("url", "X")))
    (facts,) = seed(engine, "x", [conflict], seeding_time, policy)
    assert facts.identity_conflict == 1
    with engine.begin() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.job)) == 1
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.observation)) == 4


def test_generation_published_once_complete(engine):
    from search_engine.storage.ingest import visible

    policy = Policy.synthetic("x", [ROUTE], AT)

    def publish(p, expected):
        lease = lease_for(engine)
        with engine.begin() as conn:
            commit_page(conn, lease, p, AT, policy)
        with engine.connect() as conn:
            assert {r.body["source_key"] for r in conn.execute(visible("x"))} == expected

    publish(page("initial", [row("old")], generation=1), {"old"})
    publish(page("first", [row("one")], generation=2, publish=False), {"old"})
    publish(page("second", [row("two")], generation=2, expected_revision=1), {"one", "two"})


def test_p12_close_removes_old_content_across_scopes(engine):
    from search_engine.ports import SnapshotGone
    from search_engine.storage import PostgresStore

    route = Route(provider_id="P12", channel="REST", policy_revision="1")
    store = PostgresStore(engine)
    policy = Policy.synthetic("x", [route], AT)
    samples = []

    def accept(scope, seconds, status):
        at = AT + timedelta(seconds=seconds)
        item = row(at=at, job_status=status, job_description="remove me").model_copy(
            update={"route": route}
        )
        p = Page(route=route, delivery_key=scope, items=(item,), account_ref="a", scope=scope)
        lease = lease_for(engine)
        with engine.begin() as conn:
            return commit_page(conn, lease, p, at, policy)

    for sec in (1, 2):
        accept(str(sec), sec, "OPEN")
        samples.append(store.capture("x", (route,), AT + timedelta(seconds=sec), policy))
    accept("closure", 3, "CLOSED")
    now = AT + timedelta(seconds=3)
    with engine.connect() as conn:
        saved = conn.execute(sa.select(t.observation)).one()
        assert saved.status == "CLOSED"
        assert saved.body["job_description"] is None
        assert saved.body["job_title"] == "[CLOSED]"
        assert saved.retain_until == now + timedelta(minutes=15)
        assert max(conn.scalars(sa.select(t.snapshot.c.expires_at))) == now
    for s in samples:
        with pytest.raises(SnapshotGone):
            store.read("x", s.snapshot_id, now, policy)
    assert accept("older", 2, "OPEN").identity_conflict == 1
    assert accept("unknown", 4, "UNKNOWN").identity_conflict == 1
    assert accept("reopened", 5, "OPEN").new == 1

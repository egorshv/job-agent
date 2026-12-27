from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from search_engine.policy import BASE_FIELDS, Policy
from search_engine.ports import Observation, Route, SnapshotGone
from search_engine.storage import PostgresStore
from search_engine.storage import tables as t
from search_engine.storage.ingest import seed
from search_engine.storage.users import get_or_create_user, get_user

pytestmark = pytest.mark.postgres
AT = datetime(2026, 1, 1, tzinfo=UTC)
ROUTE = Route(provider_id="P14", channel="XML", policy_revision="1")


def row(at=AT, title="Engineer", **fields):
    return Observation(
        route=ROUTE,
        source_key="1",
        job_title=title,
        job_market=("RU",),
        market_reason="synthetic",
        collected_at=at,
        valid_until=at + timedelta(days=1),
        retain_until=at + timedelta(days=90),
        **fields,
    )


def test_late_event_and_preserved_witness(engine):
    store = PostgresStore(engine)
    p = Policy.synthetic("x", [ROUTE], AT)
    seed(engine, "x", [row()], AT, p)
    original = store.capture("x", (ROUTE,), AT, p)
    assert len(original.observations) == 1
    later = AT + timedelta(hours=2)
    seed(engine, "x", [row(later)], later, p)
    (stale,) = seed(engine, "x", [row(AT + timedelta(hours=1), "Lost")], later, p)
    assert stale.identity_conflict == 1
    new = store.capture("x", (ROUTE,), later, p)
    assert new.observations[0].collected_at == later
    assert new.observations[0].job_title == "Engineer"
    assert store.read("x", original.snapshot_id, later, p) == original
    assert not store.unavailable("x", original.snapshot_id, later)
    with pytest.raises(SnapshotGone):
        store.read("y", original.snapshot_id, AT, p)
    with pytest.raises(SnapshotGone):
        store.read("x", original.snapshot_id, AT + timedelta(days=7), p)


def test_authorized_fields_and_revocation(engine):
    store = PostgresStore(engine)
    p = Policy.synthetic("x", [ROUTE], AT)
    seed(engine, "x", [row(company_name="private")], AT, p)
    expiry = AT + timedelta(hours=1)
    reduced = Policy(
        [g.model_copy(update={"end": expiry, "fields": BASE_FIELDS}) for g in p._grants.values()]
    )
    original = store.capture("x", (ROUTE,), AT, reduced)
    assert original.expires_at == expiry
    assert original.observations[0].company_name is None
    assert store.read("x", original.snapshot_id, AT, p).observations[0].company_name is None
    with pytest.raises(SnapshotGone):
        store.read("x", original.snapshot_id, expiry, p)
    p.revoke("x", ROUTE, "search")
    with pytest.raises(SnapshotGone):
        store.read("x", original.snapshot_id, AT, p)


def test_new_commit_does_not_change_frozen_snapshot(engine):
    store = PostgresStore(engine)
    p = Policy.synthetic("x", [ROUTE], AT)
    first = row()
    seed(engine, "x", [first], AT, p)
    later = AT + timedelta(hours=2)

    def after_snapshot(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO snapshot ("):
            seed(engine, "x", [row(later, "Different")], later, p)

    sa.event.listen(engine, "after_cursor_execute", after_snapshot)
    snap = store.capture("x", (ROUTE,), later, p)
    sa.event.remove(engine, "after_cursor_execute", after_snapshot)
    assert snap.observations[0].observation_id == first.observation_id
    assert store.capture("x", (ROUTE,), later, p).observations[0].job_title == "Different"
    assert first.observation_id in store.unavailable("x", snap.snapshot_id, later)
    with engine.begin() as conn:
        conn.execute(
            t.snapshot_member.delete().where(t.snapshot_member.c.snapshot_id == snap.snapshot_id)
        )
    with pytest.raises(SnapshotGone):
        store.read("x", snap.snapshot_id, later, p)


def test_revoke_replay_and_cleanup(engine):
    from search_engine.storage.lifecycle import reconcile_restore, revoke

    store = PostgresStore(engine)
    p = Policy.synthetic("x", [ROUTE], AT)
    seed(engine, "x", [row(identity_keys=(("ats", "123"),))], AT, p)
    original = store.capture("x", (ROUTE,), AT, p)
    # A roll back emulates an older copy from before a revocation was applied.
    with engine.begin() as conn:
        revoke(conn, "x", ROUTE, AT)
        conn.rollback()
    assert store.read("x", original.snapshot_id, AT, p)
    result = reconcile_restore(engine, "x", [ROUTE], AT)
    assert result["observation"] == result["job"] == result["snapshot"] == 1
    assert reconcile_restore(engine, "x", [ROUTE], AT)["observation"] == 0
    with pytest.raises(SnapshotGone):
        store.read("x", original.snapshot_id, AT, p)
    with pytest.raises(PermissionError):
        seed(engine, "x", [row()], AT, p)


def test_purge_deadlines(engine):
    from search_engine.storage.lifecycle import purge

    p = Policy.synthetic("x", [ROUTE], AT)
    seed(engine, "x", [row()], AT, p)
    PostgresStore(engine).capture("x", (ROUTE,), AT, p)
    changed = AT + timedelta(days=1)
    seed(engine, "x", [row(changed, "Different")], changed, p)
    with engine.begin() as conn:
        conn.execute(
            t.policy_audit.insert().values(
                owner="x",
                route_id="r",
                subject="p",
                revision="1",
                operation="store",
                reason="ALLOW",
                at=AT,
            )
        )
        user = get_or_create_user(conn, "x", AT)
        conn.execute(
            t.search_run.insert().values(
                owner="x",
                user_id=user.user_id,
                request={},
                normalized={},
                mode="local",
                created_at=AT,
            )
        )
        conn.execute(
            t.aggregate_stat.insert().values(owner="x", user_id=user.user_id, created_at=AT)
        )
        for days, name in [
            (7, "snapshot"),
            (14, "policy_audit"),
            (31, "observation"),
            (90, "search_run"),
            (365, "aggregate_stat"),
        ]:
            at = AT + timedelta(days=days)
            assert purge(conn, "x", at - timedelta(microseconds=1))[name] == 0
            assert purge(conn, "x", at)[name] == 1
        assert get_user(conn, "x") == user

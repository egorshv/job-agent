"""QA-02. Real PostgreSQL, two workers and logical recovery across private schemas."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from psycopg import sql

from search_engine.policy import Policy
from search_engine.ports import Observation, Route, SnapshotGone
from search_engine.storage import PostgresStore, migrate
from search_engine.storage import tables as t
from search_engine.storage.ingest import Page, accept_event, commit_page, route_id, seed
from search_engine.storage.lifecycle import purge, reconcile_restore, revoke
from search_engine.worker.queue import LeaseLost, claim, enqueue

pytestmark = pytest.mark.postgres
START = datetime(2026, 12, 26, 7, tzinfo=UTC)
XML = Route(provider_id="P14", channel="XML", policy_revision="qa-02")
OWNER = "qa-owner"


def observation(key):
    return Observation(
        route=XML,
        source_key=key,
        identity_keys=(("ats", key),),
        job_title="Synthetic Engineer",
        job_market=("RU",),
        market_reason="EXPLICIT_HIRING_COUNTRY",
        collected_at=START,
        valid_until=START + timedelta(hours=12),
        retain_until=START + timedelta(days=45),
    )


def page(key, **kw):
    return Page(
        route=XML,
        scope="local",
        account_ref="test",
        delivery_key=key,
        items=(observation(key),),
        cursor=f"after-{key}",
        **kw,
    )


def allocate(engine, key, at=START):
    with engine.begin() as conn:
        enqueue(conn, OWNER, "ingest", key, {"route_id": route_id(XML)}, at)
        return claim(conn, "ingest", at, owner=OWNER)


def count(conn, table, owner=OWNER):
    return conn.scalar(sa.select(sa.func.count()).select_from(table).where(table.c.owner == owner))


def test_two_workers_lose_acknowledgement_and_lease(engine):
    p = Policy.synthetic(OWNER, (XML,), START)
    work = page("first", rejected=("INVALID_TITLE",))
    expired = allocate(engine, "load")
    at = expired.until
    ready = Barrier(2, timeout=10)

    def competing_claim():
        with engine.begin() as conn:
            ready.wait()
            lease = claim(conn, "ingest", at, owner=OWNER)
            ready.wait()  # The winning row is still locked.
            return lease

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = [pool.submit(competing_claim) for _ in range(2)]
        leases = [f.result() for f in claims]
    assert leases.count(None) == 1
    winner = next(lease for lease in leases if lease)
    assert winner.task_id == expired.task_id
    assert winner.epoch == expired.epoch + 1

    # Even with the first worker's stale clock, the new lease epoch must win.
    with pytest.raises(LeaseLost), engine.begin() as conn:
        commit_page(conn, expired, work, START, p)
    with pytest.raises(InterruptedError), engine.begin() as conn:
        commit_page(conn, winner, work, at, p)
        assert count(conn, t.page_receipt) == 1
        raise InterruptedError("before commit")
    with engine.begin() as conn:
        for table in (
            t.observation,
            t.job,
            t.identity_key,
            t.page_receipt,
            t.checkpoint,
            t.ingest_run,
        ):
            assert count(conn, table) == 0
        assert conn.execute(sa.select(t.task.c.lease_epoch, t.task.c.done_at)).one() == (2, None)
    with pytest.raises(InterruptedError):
        with engine.begin() as conn:
            facts = commit_page(conn, winner, work, at, p)
        raise InterruptedError("commit acknowledged by database only")
    retry = allocate(engine, "load", at)
    with engine.begin() as conn:
        replay = commit_page(conn, retry, page("first", rejected=work.rejected), at, p)
        assert replay == facts
        assert (facts.received, facts.new, facts.invalid) == (2, 1, 1)
        for table in (
            t.observation,
            t.job,
            t.identity_key,
            t.page_receipt,
            t.checkpoint,
            t.ingest_run,
        ):
            assert count(conn, table) == 1
        assert conn.execute(sa.select(t.checkpoint.c.revision, t.checkpoint.c.cursor)).one() == (
            1,
            "after-first",
        )
        assert claim(conn, "ingest", retry.until, owner=OWNER) is None


def test_uncommitted_replacement_is_invisible_to_independent_reader(engine):
    policy = Policy.synthetic(OWNER, (XML,), START)
    store = PostgresStore(engine)
    parts = [
        page("old", generation=1),
        page("new-a", generation=2, publish=False),
        page("new-b", generation=2, expected_revision=1),
    ]
    for part in parts[:2]:
        lease = allocate(engine, part.delivery_key)
        with engine.begin() as conn:
            commit_page(conn, lease, part, START, policy)
    last = allocate(engine, parts[2].delivery_key)
    with engine.begin() as writer:
        commit_page(writer, last, parts[2], START, policy)
        with engine.connect() as reader:
            assert reader.scalar(sa.text("SELECT pg_backend_pid()")) != writer.scalar(
                sa.text("SELECT pg_backend_pid()")
            )
            assert (
                reader.scalar(sa.select(t.checkpoint.c.cursor).filter_by(generation=2))
                == "after-new-a"
            )
        old = store.capture(OWNER, (XML,), START, policy)
        assert [o.source_key for o in old.observations] == ["old"]
    current = store.capture(OWNER, (XML,), START, policy)
    assert sorted(o.source_key for o in current.observations) == ["new-a", "new-b"]
    # Supersession shortens the retention deadline but cannot rewrite a frozen witness.
    replay = store.read(OWNER, old.snapshot_id, START, policy)
    expected = old.observations[0].model_copy(update={"retain_until": START + timedelta(days=30)})
    assert replay == old.model_copy(update={"observations": (expected,)})
    assert store.unavailable(OWNER, old.snapshot_id, START) == {old.observations[0].observation_id}


@pytest.fixture
def restoration(engine):
    """Second independent migrated schema, only in the already checked loopback test DB."""
    schema = "test_restore_" + uuid4().hex
    with engine.begin() as conn:
        conn.execute(sa.schema.CreateSchema(schema))
    restored = sa.create_engine(
        engine.url,
        connect_args={"options": f"-csearch_path={schema}"},
        hide_parameters=True,
    )
    try:
        migrate(restored)
        yield restored
    finally:
        restored.dispose()
        with engine.begin() as conn:
            conn.execute(sa.schema.DropSchema(schema, cascade=True))


def backup(engine):
    # One read-only snapshot, no files and no connection to an external backup system.
    data = {}
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        with conn.connection.driver_connection.cursor() as cursor:
            for table in t.metadata.sorted_tables:
                command = sql.SQL("COPY {} TO STDOUT (FORMAT BINARY)").format(
                    sql.Identifier(table.name)
                )
                with cursor.copy(command) as stream:
                    data[table.name] = b"".join(stream)
    return data


def test_recover_pre_revocation_backup_in_clean_schema(engine, restoration):
    ledger = [XML]
    other = "qa-neighbour"
    p = Policy.synthetic(OWNER, (XML,), START)
    other_policy = Policy.synthetic(other, (XML,), START)
    store = PostgresStore(engine)
    for user, policy in [(OWNER, p), (other, other_policy)]:
        seed(engine, user, [observation("same-key")], START, policy)
    before = store.capture(OWNER, (XML,), START, p)
    unchanged = store.capture(other, (XML,), START, other_policy)
    data = backup(engine)
    at = START + timedelta(seconds=1)
    with engine.begin() as conn:
        revoke(conn, OWNER, XML, at)
    with pytest.raises(SnapshotGone):
        store.read(OWNER, before.snapshot_id, at, p)
    with engine.begin() as conn:
        assert purge(conn, OWNER, at)["observation"] == 1
        assert count(conn, t.observation) == 0
    with restoration.begin() as conn:
        assert count(conn, t.observation) == 0
        with conn.connection.driver_connection.cursor() as cursor:
            for name, binary in data.items():
                command = sql.SQL("COPY {} FROM STDIN (FORMAT BINARY)").format(sql.Identifier(name))
                with cursor.copy(command) as stream:
                    stream.write(binary)
        assert count(conn, t.observation) == 1
        assert count(conn, t.revocation) == 0

    # No application read before the separate, newer revocation ledger has been replayed.
    assert reconcile_restore(restoration, OWNER, ledger, at)["observation"] == 1
    assert reconcile_restore(restoration, OWNER, ledger, at)["observation"] == 0
    recovered = PostgresStore(restoration)
    with pytest.raises(SnapshotGone):
        recovered.read(OWNER, before.snapshot_id, at, p)
    with pytest.raises(PermissionError, match="REVOKED"):
        seed(restoration, OWNER, [observation("same-key")], at, p)
    assert recovered.read(other, unchanged.snapshot_id, at, other_policy) == unchanged
    with restoration.connect() as conn:
        assert count(conn, t.revocation) == count(conn, t.purge_task) == 1
        for table in (
            t.job,
            t.identity_key,
            t.job_link,
            t.observation,
            t.source_listing,
            t.snapshot,
            t.snapshot_member,
            t.page_receipt,
            t.checkpoint,
            t.ingest_run,
        ):
            assert count(conn, table) == 0
            assert count(conn, table, other) == 1


def test_event_arriving_after_durable_revocation(engine):
    reconcile_restore(engine, OWNER, [XML], START)
    with pytest.raises(PermissionError, match="REVOKED"), engine.begin() as conn:
        accept_event(conn, OWNER, XML, "account", "event", "synthetic", START)
    with engine.connect() as conn:
        assert count(conn, t.inbox) == count(conn, t.task) == 0

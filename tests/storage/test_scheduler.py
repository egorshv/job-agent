from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.storage import tables as t
from search_engine.storage.access import grant_service_access
from search_engine.storage.ingest import Page
from search_engine.storage.lifecycle import revoke
from search_engine.storage.users import get_or_create_user, get_user
from search_engine.worker.queue import LeaseLost, enqueue
from search_engine.worker.scheduler import Budget, Limit, Scheduler

pytestmark = pytest.mark.postgres
START = datetime(2026, 1, 1, 23, 59, 30, tzinfo=UTC)
P12 = Route(provider_id="P12", channel="REST", policy_revision="1")
SCOPE = ("x", P12, "account", "body-key")
CYCLE = timedelta(hours=4)
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)


class Clock:
    now = START

    def __call__(self):
        return self.now


def page(ticket):
    return Page(
        route=P12,
        account_ref=ticket.account_ref,
        scope=ticket.scope,
        expected_revision=ticket.revision,
        delivery_key=str(ticket.ingest_id),
        ingest_id=ticket.ingest_id,
        items=(),
    )


def test_atomic_shared_limits_and_reset_times(engine):
    clock = Clock()
    shared = Limit("owner", 3, MINUTE)
    day = Limit("account", 2, DAY)
    a = Budget(engine, "x", (shared, day, Limit("search", 1, MINUTE)), clock, route=P12)
    b = Budget(engine, "x", (shared, day, Limit("browse", 3, MINUTE)), clock, route=P12)
    assert a()
    assert not a()
    assert b()
    assert not b()
    clock.now += timedelta(seconds=30)
    assert b()  # UTC day resets; minute does not
    assert not b()
    clock.now += timedelta(seconds=30)
    assert a()
    assert not b(2)
    with engine.begin() as conn:
        revoke(conn, "x", P12, clock())
    clock.now += DAY
    assert not a()


def _charge(dsn, schema, start, results):
    # Separate processes, pools and connections. DSN is never logged.
    child = sa.create_engine(
        dsn, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True
    )
    try:
        budget = Budget(child, "x", (Limit("global", 7, MINUTE),), Clock())
        start.wait(timeout=20)
        results.put(sum(budget() for _ in range(6)))
    finally:
        child.dispose()


def test_multiprocess_budget(engine):
    ctx = get_context("spawn")
    start, results = ctx.Barrier(2), ctx.Queue()
    schema = sa.inspect(engine).default_schema_name
    jobs = [
        ctx.Process(target=_charge, args=(engine.url, schema, start, results)) for _ in range(2)
    ]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(30)
        assert job.exitcode == 0
    assert results.get(timeout=5) + results.get(timeout=5) == 7


def test_coalescing_cancel_and_leader_recovery(engine):
    clock = Clock()
    policy = Policy.synthetic("x", [P12], START)
    runs = uuid4(), uuid4()
    with engine.begin() as conn:
        user = get_or_create_user(conn, "x", START)
        for run in runs:
            conn.execute(
                t.search_run.insert().values(
                    owner="x",
                    user_id=user.user_id,
                    search_run_id=run,
                    request={},
                    normalized={},
                    mode="fresh",
                    created_at=START,
                )
            )
    barrier = Barrier(2)

    def plan(run):
        barrier.wait(timeout=10)
        return Scheduler(engine, policy, clock).acquire(*SCOPE, interval=CYCLE, run_id=run)

    with ThreadPoolExecutor(max_workers=2) as pool:
        tickets = list(pool.map(plan, runs))
    assert tickets[0].ingest_id == tickets[1].ingest_id
    leader, waiter = sorted(tickets, key=lambda x: x.lease is None)
    assert leader.lease and not waiter.lease
    s = Scheduler(engine, policy, clock)
    s.detach(leader, runs[tickets.index(leader)])
    with engine.connect() as conn:
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.run_ingest)) == 1
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.task)) == 1
    clock.now = leader.lease.until
    with pytest.raises(LeaseLost):
        s.publish(leader, page(leader))
    assert s.result(waiter) is None
    acquired = s.acquire(*SCOPE, interval=CYCLE)
    assert acquired.ingest_id == leader.ingest_id
    assert acquired.lease.epoch == 2
    assert s.publish(acquired, page(acquired)) == s.result(waiter)
    assert s.acquire(*SCOPE, interval=CYCLE, fresh=True) is None
    clock.now += CYCLE
    again = s.acquire(*SCOPE, interval=CYCLE, fresh=True)
    assert again.lease and again.revision == 1
    assert again.ingest_id != leader.ingest_id


def test_backoff_alerts_and_recovery(engine):
    clock = Clock()
    policy = Policy.synthetic("x", [P12], START)
    s = Scheduler(engine, policy, clock)
    first = s.acquire(*SCOPE, interval=CYCLE)
    s.fail(first, "TIMEOUT", MINUTE)
    assert not s.acquire(*SCOPE, interval=CYCLE, fresh=True).lease
    clock.now += MINUTE
    for expected in [(), ("MISSED_CYCLES",), ("MISSED_CYCLES", "SCHEMA_ERRORS")]:
        ticket = s.acquire(*SCOPE, interval=CYCLE)
        s.fail(ticket, "SCHEMA_ERROR")
        assert s.result(ticket).status == "FAILED"
        assert s.result(ticket).warnings == ("SCHEMA_ERROR",)
        assert s.signals(*SCOPE) == expected
        clock.now += CYCLE
    ok = s.acquire(*SCOPE, interval=CYCLE)
    s.publish(ok, page(ok))
    assert s.signals(*SCOPE) == ()
    clock.now += 3 * CYCLE
    assert s.signals(*SCOPE) == ("MISSED_CYCLES",)
    with engine.begin() as conn:
        revoke(conn, "x", P12, clock())
    assert s.acquire(*SCOPE, interval=CYCLE) is None
    assert Scheduler(engine, Policy(), clock).acquire(*SCOPE, interval=CYCLE) is None


@pytest.mark.parametrize(
    "code,delay,expected", [("RATE_LIMITED", DAY, DAY), ("ACCESS_DENIED", MINUTE, CYCLE)]
)
def test_failure_defers_next_run_without_retry(engine, code, delay, expected):
    clock = Clock()
    route = Route(provider_id="P16", channel="REST", policy_revision="1")
    scope = ("x", route, "account", "feed")
    scheduler = Scheduler(engine, Policy.synthetic("x", [route], START), clock)
    first = scheduler.acquire(*scope, interval=CYCLE)
    clock.now += MINUTE
    failed_at = clock.now
    scheduler.fail(first, code, next_allowed_at=failed_at + delay)
    assert scheduler.result(first).status == "FAILED"
    assert scheduler.result(first).warnings == (code,)
    with engine.connect() as conn:
        assert conn.execute(sa.select(t.task.c.done_at)).scalar_one() == failed_at
    clock.now = failed_at + expected - timedelta(seconds=1)
    assert scheduler.acquire(*scope, interval=CYCLE, fresh=True) is None
    clock.now = failed_at + expected
    second = scheduler.acquire(*scope, interval=CYCLE)
    assert second.lease and second.ingest_id != first.ingest_id


def test_service_roles(engine):
    # Both temporary NOLOGIN roles and all grants vanish on transaction rollback.
    api, worker = ("test_" + uuid4().hex for _ in range(2))
    with engine.connect() as conn:
        if not conn.scalar(
            sa.text("select rolcreaterole or rolsuper from pg_roles where rolname=current_user")
        ):
            pytest.skip("requires transactional NOLOGIN role setup")
        for role in (api, worker):
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
        grant_service_access(conn, api, worker)
        conn.exec_driver_sql(f"SET LOCAL ROLE {api}")
        user = get_or_create_user(conn, "owner", START)
        enqueue(conn, "owner", "search", "same", {}, START)
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.task)) == 1
        for forbidden in (
            t.app_user.delete(),
            t.app_user.update().values(owner="x"),
            t.app_user.insert().values(owner="x", user_id=uuid4(), created_at=START),
            t.observation.insert().values(owner="x"),
            t.task.update().values(cancelled=True),
            sa.select(t.quota_debit),
        ):
            with pytest.raises(sa.exc.ProgrammingError), conn.begin_nested():
                conn.execute(forbidden)
        conn.exec_driver_sql(f"SET LOCAL ROLE {worker}")
        assert get_user(conn, "owner") == user
        with pytest.raises(sa.exc.ProgrammingError), conn.begin_nested():
            get_or_create_user(conn, "x", START)
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.schedule)) == 0
        with pytest.raises(sa.exc.ProgrammingError), conn.begin_nested():
            conn.execute(t.policy_revision.delete())
        conn.rollback()

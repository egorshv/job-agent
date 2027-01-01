"""Database-serialized route planning. The network is always outside transactions."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from search_engine.ports import Clock, IngestFacts, Policy, Route
from search_engine.storage import tables as t
from search_engine.storage.ingest import Page, _digest, _guard_route, _lock, commit_page, route_id

from .queue import Lease, LeaseLost, claim, enqueue, finish, retry

DAY = timedelta(days=1)


def _seconds(window: timedelta) -> int:
    if window <= timedelta() or window.microseconds:
        raise ValueError("expected a positive whole-second interval")
    return int(window.total_seconds())


@dataclass(frozen=True)
class Limit:
    key: str
    capacity: int
    window: timedelta

    def __post_init__(self):
        _seconds(self.window)
        if not self.key or self.capacity <= 0 or self.window > DAY:
            raise ValueError("invalid budget")


class Budget:
    """Atomic all-or-none charge. Day limits reset at UTC midnight, shorter windows slide."""

    def __init__(
        self,
        engine: sa.Engine,
        owner: str,
        limits: tuple[Limit, ...],
        clock: Clock,
        *,
        route: Route | None = None,
    ):
        self.engine, self.owner, self.limits, self.clock, self.route = (
            engine,
            owner,
            limits,
            clock,
            route,
        )
        if not owner or not limits or len({(l.key, l.window) for l in limits}) != len(limits):
            raise ValueError("missing owner or ambiguous limits")

    def __call__(self, units: int = 1) -> bool:
        if type(units) is not int or units < 1:
            raise ValueError("expected positive budget units")
        with self.engine.begin() as conn:
            if self.route is not None:
                try:
                    _guard_route(conn, self.owner, route_id(self.route))
                except PermissionError:
                    return False
            _lock(conn, [_digest([self.owner, limit.key]) for limit in self.limits], namespace=4)
            at = self.clock().astimezone(UTC)
            rows = []
            for limit in self.limits:
                key = {
                    "owner": self.owner,
                    "budget_key": limit.key,
                    "window_seconds": _seconds(limit.window),
                }
                stamp = t.quota_debit.c.charged_at
                expired = (
                    stamp < at.replace(hour=0, minute=0, second=0, microsecond=0)
                    if limit.window == DAY
                    else stamp <= at - limit.window
                )
                conn.execute(t.quota_debit.delete().filter_by(**key).where(expired))
                used = (
                    conn.scalar(sa.select(sa.func.sum(t.quota_debit.c.units)).filter_by(**key)) or 0
                )
                if used + units > limit.capacity:
                    return False
                rows.append({**key, "charged_at": at, "units": units})
            stmt = insert(t.quota_debit).values(rows)
            conn.execute(
                stmt.on_conflict_do_update(
                    index_elements=list(t.quota_debit.primary_key.columns),
                    set_={"units": t.quota_debit.c.units + stmt.excluded.units},
                )
            )
            return True


def _key(owner, route, account_ref, scope):
    if not all((owner, account_ref, scope)):
        raise ValueError("missing scope")
    return {"owner": owner, "route_id": route_id(route), "account_ref": account_ref, "scope": scope}


@dataclass(frozen=True)
class Ticket:
    owner: str
    route: Route
    account_ref: str
    scope: str
    ingest_id: UUID
    lease: Lease | None
    revision: int

    @property
    def key(self):
        return _key(self.owner, self.route, self.account_ref, self.scope)


class Scheduler:
    """One transaction leader per owner/route/scope. Followers subscribe to the same run."""

    def __init__(self, engine: sa.Engine, policy: Policy, clock: Clock):
        self.engine, self.policy, self.clock = engine, policy, clock

    def acquire(
        self,
        owner: str,
        route: Route,
        account_ref: str,
        scope: str,
        *,
        interval: timedelta,
        fresh: bool = False,
        run_id: UUID | None = None,
    ) -> Ticket | None:
        at = self.clock()
        seconds = _seconds(interval)
        key = _key(owner, route, account_ref, scope)
        if any(
            not self.policy.check(owner, route, op, at).allowed
            for op in ("fetch", "process", "store", "search")
        ):
            return None
        with self.engine.begin() as conn:
            try:
                _guard_route(conn, owner, key["route_id"])
            except PermissionError:
                return None
            # A transaction advisory lock covers the absent-row case as well as failover.
            _lock(conn, [_digest(key)], namespace=5)
            conn.execute(
                insert(t.schedule)
                .values(**key, interval_seconds=seconds, next_at=at)
                .on_conflict_do_nothing()
            )
            state = conn.execute(sa.select(t.schedule).filter_by(**key).with_for_update()).one()
            ingest_id = state.active_id
            if ingest_id is None:
                # A fresh request can trigger the scheduler but never bypass a cache or backoff.
                if at < state.next_at or (
                    state.last_success and at < state.last_success + interval
                ):
                    return None
                ingest_id = uuid4()
                conn.execute(
                    t.ingest_run.insert().values(
                        owner=owner,
                        ingest_id=ingest_id,
                        route_id=key["route_id"],
                        scope=scope,
                        adapter_version="v1",
                        status="RUNNING",
                        started_at=at,
                    )
                )
                conn.execute(
                    t.schedule.update()
                    .filter_by(**key)
                    .values(active_id=ingest_id, interval_seconds=seconds)
                )
            if run_id is not None:
                conn.execute(
                    insert(t.run_ingest)
                    .values(owner=owner, search_run_id=run_id, ingest_id=ingest_id)
                    .on_conflict_do_nothing()
                )
            task_id = enqueue(
                conn, owner, "ingest", _digest(key), {**key, "ingest_id": str(ingest_id)}, at
            )
            lease = claim(conn, "ingest", at, owner=owner, task_id=task_id)
            revision = conn.scalar(
                sa.select(t.checkpoint.c.revision).filter_by(**key, generation=0)
            )
            return Ticket(owner, route, account_ref, scope, ingest_id, lease, revision or 0)

    def detach(self, ticket: Ticket, run_id: UUID):
        """A cancelled consumer does not revoke a shared task."""
        with self.engine.begin() as conn:
            conn.execute(
                t.run_ingest.delete().filter_by(
                    owner=ticket.owner, search_run_id=run_id, ingest_id=ticket.ingest_id
                )
            )

    @staticmethod
    def _active(conn, ticket):
        if not ticket.lease or ticket.lease.payload.get("ingest_id") != str(ticket.ingest_id):
            raise LeaseLost
        state = conn.execute(
            sa.select(t.schedule).filter_by(**ticket.key).with_for_update()
        ).one_or_none()
        if not state or state.active_id != ticket.ingest_id:
            raise LeaseLost
        return state

    def publish(self, ticket: Ticket, page: Page) -> IngestFacts:
        """One checked page for an entire bounded poll. No transaction spans a network call."""
        if (
            ticket.ingest_id != page.ingest_id
            or not page.publish
            or page.generation
            or page.expected_revision != ticket.revision
            or page.mapper_version != "v1"
        ):
            raise ValueError("invalid scheduled page")
        with self.engine.begin() as conn:
            _guard_route(conn, ticket.owner, route_id(ticket.route))
            state = self._active(conn, ticket)
            facts = commit_page(
                conn, ticket.lease, page, self.clock(), self.policy, clock=self.clock
            )
            if facts.ingest_id != ticket.ingest_id:
                raise ValueError("delivery reused across polls")
            now = self.clock()
            if now >= ticket.lease.until:
                raise LeaseLost
            conn.execute(
                t.schedule.update()
                .filter_by(**ticket.key)
                .values(
                    active_id=None,
                    last_success=now,
                    missed=0,
                    schema_errors=0,
                    next_at=now + timedelta(seconds=state.interval_seconds),
                )
            )
            return facts

    def fail(
        self,
        ticket: Ticket,
        code: str,
        retry_after: timedelta | None = None,
        *,
        next_allowed_at: datetime | None = None,
    ) -> None:
        """Retry the same ingest or end it and defer the next poll until next_allowed_at."""
        if not code or len(code) > 64 or not code.replace("_", "").isalnum() or not code.isupper():
            raise ValueError("invalid fault code")
        now = self.clock()
        with self.engine.begin() as conn:
            state = self._active(conn, ticket)
            conn.execute(
                t.attempt.insert().values(
                    owner=ticket.owner, ingest_id=ticket.ingest_id, at=now, fault_code=code
                )
            )
            schema_errors = (
                state.schema_errors + 1 if code in {"SCHEMA", "SCHEMA_ERROR", "INVALID_JSON"} else 0
            )
            if retry_after is not None:
                if retry_after <= timedelta():
                    raise ValueError("nonpositive retry")
                retry(conn, ticket.lease, now, now + retry_after)
                conn.execute(
                    t.schedule.update().filter_by(**ticket.key).values(schema_errors=schema_errors)
                )
                return
            finish(conn, ticket.lease, now)
            conn.execute(
                t.ingest_run.update()
                .filter_by(owner=ticket.owner, ingest_id=ticket.ingest_id)
                .values(status="FAILED", finished_at=now, facts={"warnings": [code]})
            )
            period = timedelta(seconds=state.interval_seconds)
            next_at = now + period
            if next_allowed_at is not None:
                next_at = max(next_at, next_allowed_at)
            conn.execute(
                t.schedule.update()
                .filter_by(**ticket.key)
                .values(
                    active_id=None,
                    missed=state.missed + 1 + (now - state.next_at) // period,
                    schema_errors=schema_errors,
                    next_at=next_at,
                )
            )

    def result(self, ticket: Ticket) -> IngestFacts | None:
        with self.engine.connect() as conn:
            row = conn.execute(
                sa.select(t.ingest_run).filter_by(
                    owner=ticket.owner,
                    ingest_id=ticket.ingest_id,
                    route_id=route_id(ticket.route),
                    scope=ticket.scope,
                )
            ).one_or_none()
            if not row or row.finished_at is None:
                return None
            return IngestFacts(
                ingest_id=ticket.ingest_id,
                provider_id=ticket.route.provider_id,
                status=row.status,
                **row.facts,
            )

    def signals(self, owner: str, route: Route, account_ref: str, scope: str) -> tuple[str, ...]:
        with self.engine.connect() as conn:
            state = conn.execute(
                sa.select(t.schedule).filter_by(**_key(owner, route, account_ref, scope))
            ).one_or_none()
        if not state:
            return ()
        missed = state.missed + max(
            0, (self.clock() - state.next_at) // timedelta(seconds=state.interval_seconds)
        )
        signals = []
        if missed >= 2:
            signals.append("MISSED_CYCLES")
        if state.schema_errors >= 3:
            signals.append("SCHEMA_ERRORS")
        return tuple(signals)

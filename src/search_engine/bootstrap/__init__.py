"""Transactional submission and worker orchestration. Network I/O is outside DB transactions."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from search_engine.api.spec import Accepted, RunView
from search_engine.bootstrap.replay import Replay
from search_engine.policy import Policy
from search_engine.ports import Query, SnapshotGone
from search_engine.ports.memory import NoNetwork
from search_engine.providers import Registry
from search_engine.search import Engine
from search_engine.storage import PostgresStore
from search_engine.storage import tables as t
from search_engine.storage.cached import CachedStore
from search_engine.storage.ingest import route_id
from search_engine.storage.users import get_or_create_user
from search_engine.worker.queue import LeaseLost, claim, enqueue, finish


def now():
    return datetime.now(UTC)


class Problem(Exception):
    def __init__(self, status, code, path=""):
        self.status, self.code, self.path = status, code, path
        super().__init__(code)


def _where(owner, run_id):
    return sa.and_(t.search_run.c.owner == owner, t.search_run.c.search_run_id == run_id)


def _row(conn, owner, run_id):
    row = conn.execute(sa.select(t.search_run).where(_where(owner, run_id))).one_or_none()
    if row is None:
        raise Problem(404, "NOT_FOUND")
    return row


class Service:
    def __init__(
        self,
        engine,
        *,
        credentials,
        registry=None,
        policy=None,
        clock=now,
        ingestion=None,
        page_size=20,
        cursor_secret=None,
        store=None,
    ):
        self.db = engine
        self.credentials = credentials
        self.registry = registry or Registry()
        self.policy = policy or Policy()
        self.clock = clock
        self.ingestion = ingestion or NoNetwork()
        self.store = store or PostgresStore(engine)
        self.worker_store = store or CachedStore(engine)
        self.search = Engine()
        self._replay = Replay()
        if not 1 <= page_size <= 100 or (cursor_secret is not None and len(cursor_secret) < 32):
            raise ValueError("Invalid delivery configuration")
        self.page_size, self.cursor_secret = page_size, cursor_secret

    def submit(self, owner, payload, mode="auto", snapshot_id=None, key=None):
        query = self.search.normalize(payload)
        return self.submit_normalized(owner, payload, query, mode, snapshot_id, key)

    def submit_normalized(
        self, owner, payload, query, mode="auto", snapshot_id=None, key=None, *, run_id=None
    ):
        if mode not in ("auto", "fresh", "local") or (snapshot_id and mode == "fresh"):
            raise Problem(422, "INVALID_MODE", "X-Refresh-Mode")
        if key is not None and (
            not key.strip() or len(key) > 128 or not key.isascii() or not key.isprintable()
        ):
            raise Problem(422, "INVALID_KEY", "Idempotency-Key")
        if snapshot_id:
            mode = "local"
        digest = sha256(
            json.dumps(
                [payload, mode, str(snapshot_id)], sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        run_id = run_id or uuid4()
        at = self.clock()
        # One writer per (owner, key). The unique constraint also fences competing callers.
        with self.db.begin() as conn:
            if key:
                conn.execute(
                    sa.text("select pg_advisory_xact_lock(4,hashtext(:k))"),
                    {"k": owner + "|" + key},
                )
                previous = conn.execute(
                    sa.select(t.search_run).filter_by(owner=owner, idempotency_key=key)
                ).one_or_none()
                if previous:
                    if previous.fingerprint != digest:
                        raise Problem(409, "KEY_CONFLICT")
                    return Accepted(search_run_id=previous.search_run_id, status=previous.status)
            if snapshot_id:
                snap = conn.execute(
                    sa.select(t.snapshot).filter_by(owner=owner, snapshot_id=snapshot_id)
                ).one_or_none()
                if not snap or snap.expires_at <= at:
                    raise SnapshotGone
            user = get_or_create_user(conn, owner, at)
            conn.execute(
                t.search_run.insert().values(
                    owner=owner,
                    user_id=user.user_id,
                    search_run_id=run_id,
                    request=payload,
                    normalized=query.model_dump(mode="json"),
                    mode=mode,
                    snapshot_id=snapshot_id,
                    idempotency_key=key,
                    fingerprint=digest,
                    created_at=at,
                    warnings=list(query.warnings),
                )
            )
            enqueue(conn, owner, "search", str(run_id), {"id": str(run_id)}, at)
        return Accepted(search_run_id=run_id, status="QUEUED")

    def get(self, owner, run_id):
        with self.db.connect() as conn:
            row = _row(conn, owner, run_id)
            if row.snapshot_id and row.finished_at and row.status in {"COMPLETED", "PARTIAL"}:
                self._validate_manifest(conn, owner, row.snapshot_id, self.clock())
        return RunView(
            search_run_id=run_id,
            status=row.status,
            request=row.request,
            normalized=row.normalized,
            mode=row.mode,
            snapshot_id=row.snapshot_id,
            created_at=row.created_at.isoformat(),
            started_at=row.started_at.isoformat() if row.started_at else None,
            finished_at=row.finished_at.isoformat() if row.finished_at else None,
            report=row.report,
            warnings=row.warnings,
        )

    def results(self, actor, run_id, cursor=None):
        from search_engine.delivery import project

        return project(self, actor, run_id, cursor)

    def _validate_manifest(self, conn, owner, snapshot_id, at):
        from search_engine.ports import Route

        row = conn.execute(
            sa.select(t.snapshot).filter_by(owner=owner, snapshot_id=snapshot_id)
        ).one_or_none()
        if not row or row.expires_at <= at:
            raise SnapshotGone
        revoked = set(conn.scalars(sa.select(t.revocation.c.route_id).filter_by(owner=owner)))
        for data in row.routes:
            route = Route.model_validate(data)
            if (
                route_id(route) in revoked
                or not self.policy.check(owner, route, "search", at).allowed
            ):
                raise SnapshotGone

    def _update(self, lease, status):
        with self.db.begin() as conn:
            # Fencing the lease also guards intermediate state writes against a retry.
            current = conn.scalar(
                sa.select(t.task.c.lease_epoch)
                .filter_by(task_id=lease.task_id, owner=lease.owner, done_at=None)
                .with_for_update()
            )
            if current != lease.epoch or self.clock() >= lease.until:
                raise LeaseLost
            conn.execute(
                t.search_run.update()
                .where(_where(lease.owner, UUID(lease.payload["id"])))
                .values(status=status)
            )

    def work_once(self):
        at = self.clock()
        with self.db.begin() as conn:
            lease = claim(conn, "search", at, ttl=timedelta(minutes=3))
            if not lease:
                return False
            owner, run_id = lease.owner, UUID(lease.payload["id"])
            row = conn.execute(
                t.search_run.update()
                .where(_where(owner, run_id))
                .values(status="PLANNING", started_at=at)
                .returning(t.search_run)
            ).one_or_none()
            if row is None:
                # History may have expired while the worker was offline.
                finish(conn, lease, at)
                return True
        try:
            self._execute(row, lease, at)
        except LeaseLost:
            return False
        except (SnapshotGone, PermissionError, ValueError, TimeoutError) as exc:
            code = (
                "SNAPSHOT_GONE"
                if isinstance(exc, SnapshotGone)
                else "POLICY_CHANGED"
                if isinstance(exc, PermissionError)
                else "EXECUTION_ERROR"
            )
            with self.db.begin() as conn:
                end = self.clock()
                finish(conn, lease, end)
                conn.execute(
                    t.search_run.update()
                    .where(_where(owner, run_id))
                    .values(status="FAILED", finished_at=end, warnings=[code])
                )
        return True

    def _execute(self, row, lease, started):
        owner, run_id = row.owner, row.search_run_id
        query = Query.model_validate(row.normalized)
        plans = self.registry.plan(owner, query, row.mode, started, self.policy)
        refresh = tuple(p for p in plans if p.selected and p.reason == "REFRESH")
        facts = ()
        if row.snapshot_id:
            snapshot = self.worker_store.read(owner, row.snapshot_id, self.clock(), self.policy)
            plans = tuple(
                p.model_copy(
                    update={"selected": False, "reason": "OUTSIDE_SNAPSHOT", "coverage": "NONE"}
                )
                if p.selected and p.route not in snapshot.routes
                else p
                for p in plans
            )
        else:
            if refresh and row.mode != "local":
                self._update(lease, "WAITING")
                facts = self.ingestion.refresh(owner, refresh, self.clock(), self.policy)
            routes = tuple(dict.fromkeys(p.route for p in plans if p.selected and p.route))
            snapshot = self.store.capture(owner, routes, self.clock(), self.policy)
            plans = tuple(
                p.model_copy(
                    update={"selected": False, "reason": "ACCESS_REVOKED", "coverage": "NONE"}
                )
                if p.selected and p.route not in snapshot.routes
                else p
                for p in plans
            )
        self._update(lease, "MATCHING")
        if row.snapshot_id and not facts:
            result, report = self._replay.run(self.search, query, snapshot, plans)
        else:
            result = self.search.evaluate(query, snapshot)
            report = self.search.report(snapshot, result, plans, facts)
        self._update(lease, "FINALIZING")
        identity = {"owner": owner, "search_run_id": run_id}
        with self.db.begin() as conn:
            self._validate_manifest(conn, owner, snapshot.snapshot_id, self.clock())
            _publish(conn, owner, run_id, snapshot.snapshot_id, result)
            grouped = {}
            for plan in plans:
                grouped.setdefault(plan.provider_id, []).append(plan.model_dump(mode="json"))
            if grouped:
                conn.execute(
                    t.run_provider.insert(),
                    [
                        {**identity, "provider_id": provider, "plan": {"legs": legs}}
                        for provider, legs in grouped.items()
                    ],
                )
            for fact in {f.ingest_id: f for f in facts}.values():
                routes = {
                    p.route for p in plans if p.route and p.route.provider_id == fact.provider_id
                }
                route = fact.route or (next(iter(routes)) if len(routes) == 1 else None)
                if route is None or route not in routes:
                    raise ValueError("AMBIGUOUS_INGEST_ROUTE")
                conn.execute(
                    insert(t.ingest_run)
                    .values(
                        owner=owner,
                        ingest_id=fact.ingest_id,
                        route_id=route_id(route),
                        scope="search",
                        adapter_version="v1",
                        status=fact.status,
                        started_at=started,
                        finished_at=self.clock(),
                        facts=fact.model_dump(mode="json"),
                    )
                    .on_conflict_do_nothing()
                )
                conn.execute(t.run_ingest.insert().values(**identity, ingest_id=fact.ingest_id))
            end = self.clock()
            report["duration_seconds"] = (end - started).total_seconds()
            report["as_of"] = snapshot.as_of.isoformat()
            report["warnings"] = sorted(set(report["warnings"]).union(query.warnings))
            finish(conn, lease, end)
            conn.execute(
                t.search_run.update()
                .where(_where(owner, run_id))
                .values(
                    snapshot_id=snapshot.snapshot_id,
                    finished_at=end,
                    status=report["status"],
                    warnings=report["warnings"],
                    report=report,
                )
            )


def _publish(conn, owner, run_id, snapshot_id, result):
    """COPY stays inside the same transaction as lease completion and visible status."""
    pending = result.evidence
    # When one empty reason dominates, PostgreSQL already has the other row
    # attributes in the immutable manifest. Keep every rejection, avoid resending it.
    if len(pending) >= 500:
        counts = Counter(
            e.reason for e in pending if not e.matched_keywords and not e.excluded_keywords
        )
        if counts:
            reason, size = counts.most_common(1)[0]
            if size > 0.8 * len(pending):
                pending = [
                    e
                    for e in pending
                    if e.reason != reason or e.matched_keywords or e.excluded_keywords
                ]
                with conn.connection.driver_connection.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO match_evidence(owner,search_run_id,observation_id,job_id,reason)
                        SELECT owner, %s, observation_id, job_id, %s FROM snapshot_member
                        WHERE owner=%s AND snapshot_id=%s AND NOT (observation_id = ANY(%s::uuid[]))
                    """,
                        (run_id, reason, owner, snapshot_id, [e.observation_id for e in pending]),
                    )
                    if cur.rowcount != size:
                        raise SnapshotGone
    with conn.connection.driver_connection.cursor() as cur:
        if pending:
            with cur.copy(
                "COPY match_evidence(owner,search_run_id,observation_id,job_id,reason,matched_keywords,excluded_keywords) FROM STDIN"
            ) as sink:
                for e in pending:
                    sink.write_row(
                        (
                            owner,
                            run_id,
                            e.observation_id,
                            e.job_id,
                            e.reason,
                            json.dumps(e.matched_keywords),
                            json.dumps(e.excluded_keywords),
                        )
                    )
        if result.results:
            with cur.copy(
                'COPY search_result(owner,search_run_id,job_id,representative,"references",title_conflict) FROM STDIN'
            ) as sink:
                for r in result.results:
                    sink.write_row(
                        (
                            owner,
                            run_id,
                            r.job_id,
                            r.representative,
                            json.dumps(r.references, default=str),
                            r.title_conflict,
                        )
                    )

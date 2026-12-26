"""Manifest-based PostgreSQL snapshots. Freezing membership never copies content."""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa

from search_engine.ports import Observation, Policy, Route, Snapshot, SnapshotGone, restrict_fields

from . import tables as t
from .ingest import route_id, visible


def _revoked(conn, owner):
    return set(conn.scalars(sa.select(t.revocation.c.route_id).filter_by(owner=owner)))


class PostgresStore:
    def __init__(self, engine: sa.Engine):
        self.engine = engine

    def transaction(self):
        return self.engine.begin()

    def capture(
        self, owner: str, routes: tuple[Route, ...], at: datetime, policy: Policy
    ) -> Snapshot:
        snapshot_id = uuid4()
        with (
            self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
            conn.begin(),
        ):
            revoked = _revoked(conn, owner)
            generation = policy.generation
            decisions = {
                r: policy.check(owner, r, "search", at)
                for r in routes
                if route_id(r) not in revoked
            }
            allowed = tuple(r for r, d in decisions.items() if d.allowed)
            fields = {route_id(r): sorted(decisions[r].fields) for r in allowed}
            deadlines = [decisions[r].valid_until for r in allowed if decisions[r].valid_until]
            expires = min([at + timedelta(days=7), *deadlines])
            key = {"owner": owner, "snapshot_id": snapshot_id}
            conn.execute(
                t.snapshot.insert().values(
                    **key,
                    as_of=at,
                    expires_at=expires,
                    routes=[r.model_dump() for r in allowed],
                    generation=generation,
                    member_count=0,
                    rules={
                        "title": "title-v1",
                        "market": "market-v1",
                        "schema": "1.0",
                        "fields": fields,
                    },
                )
            )
            o = t.observation.c
            selected = (
                visible(owner)
                .where(o.route_id.in_(list(fields)), o.retain_until > at, o.last_seen_at <= at)
                .distinct(o.listing_id)
                .order_by(o.listing_id, o.last_seen_at.desc(), o.observation_id)
                .with_only_columns(
                    o.owner,
                    sa.literal(snapshot_id),
                    o.observation_id,
                    o.job_id,
                    o.last_seen_at,
                    o.valid_until,
                    maintain_column_froms=True,
                )
            )
            conn.execute(
                t.snapshot_member.insert().from_select(
                    [
                        "owner",
                        "snapshot_id",
                        "observation_id",
                        "job_id",
                        "witness_at",
                        "valid_until",
                    ],
                    selected,
                )
            )
            count, earliest = conn.execute(
                sa.select(sa.func.count(), sa.func.min(o.retain_until))
                .select_from(t.snapshot_member.join(t.observation))
                .where(
                    t.snapshot_member.c.owner == owner,
                    t.snapshot_member.c.snapshot_id == snapshot_id,
                )
            ).one()
            if earliest:
                expires = min(expires, earliest)
            conn.execute(
                t.snapshot.update().filter_by(**key).values(member_count=count, expires_at=expires)
            )
            if policy.generation != generation:
                raise SnapshotGone
        # A concurrent revocation between commit and read must affect even the first response.
        return self.read(owner, snapshot_id, at, policy)

    def read(self, owner: str, snapshot_id: UUID, at: datetime, policy: Policy) -> Snapshot:
        with self.engine.connect() as conn:
            header = conn.execute(
                sa.select(t.snapshot).filter_by(owner=owner, snapshot_id=snapshot_id)
            ).one_or_none()
            if not header or header.expires_at <= at:
                raise SnapshotGone
            routes = tuple(Route.model_validate(r) for r in header.routes)
            generation = policy.generation
            decisions = {}
            for route in routes:
                decision = policy.check(owner, route, "search", at)
                if not decision.allowed:
                    raise SnapshotGone
                original = header.rules.get("fields", {}).get(route_id(route), [])
                decisions[route] = decision.model_copy(
                    update={"fields": decision.fields.intersection(original)}
                )
            o = t.observation.c
            m = t.snapshot_member.c
            rows = conn.execute(
                sa.select(
                    sa.cast(o.body, sa.Text), m.witness_at, m.valid_until, o.retain_until, m.job_id
                )
                .select_from(t.snapshot_member.join(t.observation))
                .where(m.owner == owner, m.snapshot_id == snapshot_id, o.retain_until > at)
                .order_by(m.observation_id)
            )
            observations = []
            for body, seen, valid, retain, job in rows:
                row = Observation.model_validate_json(body)
                if row.route not in decisions:
                    raise SnapshotGone
                if (seen, valid, retain, job) != (
                    row.collected_at,
                    row.valid_until,
                    row.retain_until,
                    row.job_id,
                ):
                    row = row.model_copy(
                        update={
                            "collected_at": seen,
                            "valid_until": valid,
                            "retain_until": retain,
                            "job_id": job,
                        }
                    )
                observations.append(restrict_fields(row, decisions[row.route]))
            if (
                len(observations) != header.member_count
                or policy.generation != generation
                or _revoked(conn, owner).intersection(map(route_id, routes))
            ):
                raise SnapshotGone
            return Snapshot(
                snapshot_id=snapshot_id,
                owner=owner,
                as_of=header.as_of,
                expires_at=header.expires_at,
                generation=header.generation,
                routes=routes,
                observations=tuple(observations),
            )

    def unavailable(self, owner: str, snapshot_id: UUID, at: datetime) -> set[UUID]:
        """Do not show a removed, superseded or closed witness on a subsequent page."""
        o = t.observation.c
        m = t.snapshot_member.c
        with self.engine.connect() as conn:
            header = conn.execute(
                sa.select(t.snapshot).filter_by(owner=owner, snapshot_id=snapshot_id)
            ).one_or_none()
            if not header or header.expires_at <= at:
                raise SnapshotGone
            closed_jobs = (
                visible(owner)
                .where(o.status == "CLOSED", o.body["authoritative"].as_boolean())
                .with_only_columns(o.job_id, maintain_column_froms=True)
            )
            denied = (
                sa.select(m.observation_id)
                .select_from(t.snapshot_member.join(t.observation))
                .where(
                    m.owner == owner,
                    m.snapshot_id == snapshot_id,
                    sa.or_(
                        o.status == "CLOSED",
                        o.superseded_at.is_not(None),
                        o.retain_until <= at,
                        m.valid_until.is_(None),
                        m.valid_until <= at,
                        o.route_id.in_(_revoked(conn, owner)),
                        o.job_id.in_(closed_jobs),
                    ),
                )
            )
            return set(conn.scalars(denied))

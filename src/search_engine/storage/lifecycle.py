"""ADR-0015. Revocation ledger is supplied out-of-band before reopening a restored DB."""

from collections.abc import Iterable
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from search_engine.ports import Route

from . import tables as t
from .ingest import route_id


def revoke(conn: sa.Connection, owner: str, route: Route, at: datetime):
    """Durably close an entire route. Selective delivery permission uses Policy.revoke."""
    rid = route_id(route)
    conn.execute(
        sa.text("select pg_advisory_xact_lock(3,hashtext(:key))"), {"key": owner + ":" + rid}
    )
    key = {"owner": owner, "route_id": rid}
    result = conn.execute(
        insert(t.revocation)
        .values(**key, revoked_at=at)
        .on_conflict_do_nothing()
        .returning(t.revocation.c.route_id)
    )
    if result.scalar_one_or_none() is not None:
        conn.execute(t.purge_task.insert().values(**key, due_at=at))


def purge(conn: sa.Connection, owner: str, at: datetime) -> dict[str, int]:
    """Apply deadlines to a single owner; safe to restart after rollback or restore."""
    revoked = sa.select(t.revocation.c.route_id).filter_by(owner=owner)
    o = t.observation.c
    expired = (o.owner == owner) & ((o.retain_until <= at) | o.route_id.in_(revoked))
    invalid = (
        sa.select(t.snapshot_member.c.snapshot_id)
        .select_from(t.snapshot_member.join(t.observation))
        .where(expired)
    )
    s = t.snapshot.c
    victims = sa.select(s.snapshot_id).where(
        s.owner == owner, sa.or_(s.expires_at <= at, s.snapshot_id.in_(invalid))
    )
    run = t.search_run.c
    affected = sa.select(run.search_run_id).where(run.owner == owner, run.snapshot_id.in_(victims))
    # Never leave observation references, source counters or cached results for invalid runs.
    for tab in (t.match_evidence, t.search_result, t.run_provider, t.run_ingest):
        conn.execute(tab.delete().where(tab.c.owner == owner, tab.c.search_run_id.in_(affected)))
    conn.execute(
        t.search_run.update()
        .where(run.owner == owner, run.snapshot_id.in_(victims))
        .values(report=sa.null(), warnings=[])
    )
    counts = {}

    def drop(table, condition):
        counts[table.name] = conn.execute(
            table.delete().where(table.c.owner == owner, condition)
        ).rowcount

    drop(t.snapshot, s.snapshot_id.in_(victims))
    drop(t.observation, expired)
    for table in (t.checkpoint, t.inbox, t.page_receipt, t.ingest_run, t.schedule):
        drop(table, table.c.route_id.in_(revoked))
    # Shared identities outlive a removed source only when independently evidenced.
    drop(
        t.source_listing,
        ~sa.exists(
            sa.select(1).where(o.owner == owner, o.listing_id == t.source_listing.c.listing_id)
        ),
    )
    drop(t.job, ~sa.exists(sa.select(1).where(o.owner == owner, o.job_id == t.job.c.job_id)))
    if counts["observation"]:
        known = (
            sa.select(
                o.job_id,
                sa.func.jsonb_array_elements(
                    o.body["identity_keys"], type_=sa.dialects.postgresql.JSONB
                ).label("pair"),
            )
            .where(o.owner == owner)
            .subquery()
        )
        ik = t.identity_key.c
        drop(
            t.identity_key,
            ~sa.exists(
                sa.select(1).where(
                    known.c.job_id == ik.job_id,
                    known.c.pair[0].astext == ik.namespace,
                    known.c.pair[1].astext == ik.external_key,
                )
            ),
        )
    drop(t.search_run, run.created_at <= at - timedelta(days=90))
    drop(t.policy_audit, t.policy_audit.c.at <= at - timedelta(days=14))
    drop(t.attempt, t.attempt.c.at <= at - timedelta(days=14))
    drop(t.aggregate_stat, t.aggregate_stat.c.created_at <= at - timedelta(days=365))
    drop(
        t.task,
        sa.or_(
            t.task.c.done_at <= at - timedelta(days=14),
            t.task.c.payload["route_id"].astext.in_(revoked),
        ),
    )
    conn.execute(
        t.purge_task.update()
        .where(
            t.purge_task.c.owner == owner,
            t.purge_task.c.due_at <= at,
            t.purge_task.c.done_at.is_(None),
        )
        .values(done_at=at)
    )
    return counts


def reconcile_restore(engine: sa.Engine, owner: str, ledger: Iterable[Route], at: datetime):
    """Call in isolation with a complete, authoritative revocation ledger, never an old DB copy."""
    with engine.begin() as conn:
        for route in sorted(ledger, key=route_id):
            revoke(conn, owner, route, at)
        return purge(conn, owner, at)

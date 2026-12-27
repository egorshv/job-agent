"""Transactional queue. Callers hold a connection during bookkeeping only."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import Connection, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from search_engine.storage.tables import task


class QueueBusy(SQLAlchemyError):
    """Retry the enclosing transaction rather than spinning under contention."""


class LeaseLost(Exception):
    """Raise through the transaction boundary so all work is rolled back."""


@dataclass(frozen=True)
class Lease:
    owner: str
    task_id: UUID
    epoch: int
    kind: str
    payload: dict
    until: datetime


def enqueue(
    conn: Connection, owner: str, kind: str, work_key: str, payload: dict, at: datetime
) -> UUID:
    """One active task per owner/kind/key. A subscriber cannot overwrite its input."""
    c = task.c
    statement = insert(task).values(
        owner=owner, kind=kind, work_key=work_key, payload=payload, next_at=at
    )
    statement = statement.on_conflict_do_nothing(
        index_elements=[c.owner, c.kind, c.work_key], index_where=c.done_at.is_(None)
    ).returning(c.task_id)
    # A subscriber has no UPDATE privilege. Retry if the winner finished between statements.
    for _ in range(4):
        task_id = conn.scalar(statement)
        if task_id is not None:
            return task_id
        existing = conn.scalar(
            select(c.task_id).where(
                c.owner == owner, c.kind == kind, c.work_key == work_key, c.done_at.is_(None)
            )
        )
        if existing is not None:
            return existing
    raise QueueBusy("ACTIVE_WORK_CHURN")


def claim(
    conn: Connection,
    kind: str,
    at: datetime,
    ttl: timedelta = timedelta(minutes=2),
    *,
    owner: str | None = None,
    task_id: UUID | None = None,
) -> Lease | None:
    if ttl <= timedelta():
        raise ValueError("nonpositive lease")
    c = task.c
    query = (
        select(c.owner, c.task_id)
        .where(
            c.kind == kind,
            c.done_at.is_(None),
            c.next_at <= at,
            or_(c.lease_until.is_(None), c.lease_until <= at),
        )
        .order_by(c.next_at, c.task_id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if owner is not None:
        query = query.where(c.owner == owner)
    if task_id is not None:
        query = query.where(c.task_id == task_id)
    key = conn.execute(query).one_or_none()
    if key is None:
        return None
    row = conn.execute(
        update(task)
        .where(c.owner == key.owner, c.task_id == key.task_id)
        .values(lease_epoch=c.lease_epoch + 1, lease_until=at + ttl)
        .returning(c.lease_epoch, c.payload)
    ).one()
    return Lease(key.owner, key.task_id, row.lease_epoch, kind, row.payload, at + ttl)


def _end(conn: Connection, lease: Lease, at: datetime, **values):
    c = task.c
    result = conn.execute(
        update(task)
        .where(
            c.owner == lease.owner,
            c.kind == lease.kind,
            c.task_id == lease.task_id,
            c.lease_epoch == lease.epoch,
            c.done_at.is_(None),
            c.lease_until > at,
        )
        .values(lease_until=None, **values)
    )
    if result.rowcount != 1:
        raise LeaseLost


def finish(conn: Connection, lease: Lease, at: datetime):
    _end(conn, lease, at, done_at=at)


def retry(conn: Connection, lease: Lease, at: datetime, next_at: datetime):
    if next_at < at:
        raise ValueError("retry in the past")
    _end(conn, lease, at, next_at=next_at)

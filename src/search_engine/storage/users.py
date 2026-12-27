"""One persistent identity per trusted owner, independent of service credentials."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from pydantic import AwareDatetime, Field
from sqlalchemy.dialects.postgresql import insert

from search_engine.ports import Record

from .tables import app_user


class User(Record):
    owner: str = Field(pattern=r"\S")
    user_id: UUID
    created_at: AwareDatetime


def get_user(conn: sa.Connection, owner: str) -> User | None:
    row = conn.execute(sa.select(app_user).filter_by(owner=owner)).mappings().one_or_none()
    return User.model_validate(row) if row is not None else None


def get_or_create_user(conn: sa.Connection, owner: str, at: datetime) -> User:
    """Resolve the operator in the caller's transaction, without updating an existing user."""
    if not owner.strip() or at.utcoffset() is None:
        raise ValueError("Expected a nonblank owner and a timezone-aware timestamp")
    user = get_user(conn, owner)
    if user is not None:
        return user
    conn.execute(
        insert(app_user)
        .values(owner=owner, created_at=at)
        .on_conflict_do_nothing(index_elements=["owner"])
    )
    # A separate statement at READ COMMITTED also sees a concurrent winner's UUID.
    row = conn.execute(sa.select(app_user).filter_by(owner=owner)).mappings().one()
    return User.model_validate(row)

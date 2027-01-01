"""PostgreSQL operations for a verified account in the caller's transaction."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from search_engine.ports.accounts import Account, SavedSearch, SearchInput, Settings

from .tables import saved_search, user_credential, user_settings
from .users import User

_ACCOUNT = (user_credential.c.owner, user_credential.c.user_id, user_credential.c.version)
_SEARCH = (
    saved_search.c.saved_search_id,
    saved_search.c.name,
    saved_search.c.request,
    saved_search.c.created_at,
)


def _scope(account: Account | User) -> dict:
    return {"owner": account.owner, "user_id": account.user_id}


def put_credential(conn: sa.Connection, user: User, password_hash: str) -> Account:
    """Administrator only. Rotate the JWT version on every password assignment."""
    stmt = insert(user_credential).values(**_scope(user), password_hash=password_hash)
    stmt = stmt.on_conflict_do_update(
        index_elements=["owner", "user_id"],
        set_={"password_hash": stmt.excluded.password_hash, "version": stmt.excluded.version},
    )
    return Account.model_validate(conn.execute(stmt.returning(*_ACCOUNT)).mappings().one())


def get_credential(conn: sa.Connection, owner: str) -> tuple[Account, str] | None:
    stmt = sa.select(*_ACCOUNT, user_credential.c.password_hash).filter_by(owner=owner)
    row = conn.execute(stmt).one_or_none()
    if row is None:
        return None
    account = Account(owner=row.owner, user_id=row.user_id, version=row.version)
    return account, row.password_hash


def get_account(conn: sa.Connection, user_id: UUID) -> Account | None:
    stmt = sa.select(*_ACCOUNT).filter_by(user_id=user_id)
    row = conn.execute(stmt).mappings().one_or_none()
    return Account.model_validate(row) if row is not None else None


def get_settings(conn: sa.Connection, account: Account) -> Settings | None:
    stmt = sa.select(user_settings.c.refresh_mode, user_settings.c.page_size)
    row = conn.execute(stmt.filter_by(**_scope(account))).mappings().one_or_none()
    return Settings.model_validate(row) if row is not None else None


def put_settings(conn: sa.Connection, account: Account, settings: Settings) -> None:
    values = settings.model_dump()
    stmt = insert(user_settings).values(**_scope(account), **values)
    conn.execute(stmt.on_conflict_do_update(index_elements=["owner", "user_id"], set_=values))


def create_search(
    conn: sa.Connection, account: Account, data: SearchInput, at: datetime
) -> SavedSearch:
    if at.utcoffset() is None:
        raise ValueError("Expected a timezone-aware timestamp")
    stmt = saved_search.insert().values(
        **_scope(account), name=data.name, request=data.request, created_at=at
    )
    return SavedSearch.model_validate(conn.execute(stmt.returning(*_SEARCH)).mappings().one())


def get_search(conn: sa.Connection, account: Account, saved_search_id: UUID) -> SavedSearch | None:
    stmt = sa.select(*_SEARCH).filter_by(**_scope(account), saved_search_id=saved_search_id)
    row = conn.execute(stmt).mappings().one_or_none()
    return SavedSearch.model_validate(row) if row is not None else None


def list_searches(
    conn: sa.Connection, account: Account, limit: int, offset: int
) -> list[SavedSearch]:
    stmt = (
        sa.select(*_SEARCH)
        .filter_by(**_scope(account))
        .order_by(saved_search.c.created_at.desc(), saved_search.c.saved_search_id)
        .limit(limit)
        .offset(offset)
    )
    return [SavedSearch.model_validate(row) for row in conn.execute(stmt).mappings()]


def update_search(
    conn: sa.Connection, account: Account, saved_search_id: UUID, data: SearchInput
) -> SavedSearch | None:
    stmt = (
        saved_search.update()
        .filter_by(**_scope(account), saved_search_id=saved_search_id)
        .values(name=data.name, request=data.request)
        .returning(*_SEARCH)
    )
    row = conn.execute(stmt).mappings().one_or_none()
    return SavedSearch.model_validate(row) if row is not None else None


def delete_search(conn: sa.Connection, account: Account, saved_search_id: UUID) -> bool:
    stmt = saved_search.delete().filter_by(**_scope(account), saved_search_id=saved_search_id)
    return conn.execute(stmt).rowcount == 1

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID

import pytest
import sqlalchemy as sa

from search_engine.storage import migrate
from search_engine.storage import tables as t
from search_engine.storage.users import get_or_create_user, get_user

pytestmark = pytest.mark.postgres
AT = datetime(2026, 1, 1, tzinfo=UTC)


def test_upgrade_links_existing_history_once(blank_engine):
    migrate(blank_engine, "0003")
    with blank_engine.begin() as conn:
        conn.exec_driver_sql("""
            INSERT INTO search_run (owner, request, normalized, mode, created_at)
            VALUES ('a', '{}', '{}', 'local', '2026-01-02 00:00+00'),
                   ('a', '{}', '{}', 'local', '2026-01-03 00:00+00')
        """)
        conn.exec_driver_sql("""
            INSERT INTO aggregate_stat (owner, created_at, counts)
            VALUES ('a', '2026-01-01 00:00+00', '{"jobs": 7}'),
                   ('b', '2026-01-02 00:00+00', '{}')
        """)
    migrate(blank_engine)
    with blank_engine.connect() as conn:
        users = {row.owner: row for row in conn.execute(sa.select(t.app_user))}
        assert set(users) == {"a", "b"}
        assert users["a"].created_at == AT
        assert users["a"].user_id != users["b"].user_id
    migrate(blank_engine)
    with blank_engine.connect() as conn:
        assert list(conn.scalars(sa.select(t.search_run.c.user_id))) == [users["a"].user_id] * 2
        stats = {row.owner: row for row in conn.execute(sa.select(t.aggregate_stat))}
        assert stats["a"].counts == {"jobs": 7}
        assert {owner: row.user_id for owner, row in stats.items()} == {
            owner: row.user_id for owner, row in users.items()
        }


def test_concurrent_first_use_returns_one_stable_user(engine):
    start = Barrier(4)

    def create(_):
        with engine.begin() as conn:
            start.wait(timeout=10)
            return get_or_create_user(conn, "a", AT)

    with ThreadPoolExecutor(max_workers=4) as pool:
        users = list(pool.map(create, range(4)))
    first = users[0]
    assert isinstance(first.user_id, UUID)
    assert first.owner == "a" and first.created_at == AT
    assert users == [first] * 4
    with engine.begin() as conn:
        assert get_user(conn, "a") == first
        assert get_user(conn, "b") is None
        assert get_or_create_user(conn, "a", AT + timedelta(days=1)) == first


def test_owner_and_user_must_match(engine):
    with engine.begin() as conn:
        a = get_or_create_user(conn, "a", AT)
        b = get_or_create_user(conn, "b", AT)
        conn.execute(t.aggregate_stat.insert().values(owner="a", user_id=a.user_id, created_at=AT))
        for invalid in (
            t.app_user.delete().where(t.app_user.c.owner == "a"),
            t.app_user.insert().values(owner="a", created_at=AT),
            t.app_user.insert().values(owner=" \t", created_at=AT),
            t.search_run.insert().values(
                owner="a", user_id=b.user_id, request={}, normalized={}, mode="local", created_at=AT
            ),
            t.aggregate_stat.insert().values(owner="b", user_id=a.user_id, created_at=AT),
        ):
            with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                conn.execute(invalid)

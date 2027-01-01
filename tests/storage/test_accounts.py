from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from search_engine.ports.accounts import SearchInput, Settings
from search_engine.storage import accounts, migrate
from search_engine.storage import tables as t
from search_engine.storage.access import grant_service_access
from search_engine.storage.users import get_or_create_user, get_user

pytestmark = pytest.mark.postgres
AT = datetime(2026, 1, 1, tzinfo=UTC)
DATA = SearchInput(name="Demo", request={"market": "RU", "title_keywords": ["Python"]})
SETTINGS = Settings(refresh_mode="local", page_size=10)


def test_upgrade_and_downgrade_preserve_existing_identity_and_history(blank_engine):
    migrate(blank_engine, "0004")
    with blank_engine.begin() as conn:
        user = get_or_create_user(conn, "a", AT)
        conn.execute(
            t.aggregate_stat.insert().values(
                owner="a", user_id=user.user_id, created_at=AT, counts={"jobs": 3}
            )
        )
    migrate(blank_engine)
    with blank_engine.begin() as conn:
        assert get_user(conn, "a") == user
        assert accounts.get_account(conn, user.user_id) is None
        assert accounts.get_credential(conn, "a") is None
        first = accounts.put_credential(conn, user, "synthetic-hash")
        assert first.user_id == user.user_id
        accounts.put_settings(conn, first, SETTINGS)
        saved = accounts.create_search(conn, first, DATA, AT)

    migrate(blank_engine)
    with blank_engine.begin() as conn:
        assert accounts.get_account(conn, user.user_id) == first
        current = accounts.put_credential(conn, user, "another-hash")
        assert current.user_id == first.user_id and current.version != first.version
        assert accounts.get_credential(conn, "a") == (current, "another-hash")
        assert accounts.get_account(conn, user.user_id) == current
        assert accounts.get_settings(conn, current) == SETTINGS
        assert accounts.get_search(conn, current, saved.saved_search_id) == saved

        config = Config()
        config.set_main_option("script_location", str(Path(__file__).parents[2] / "migrations"))
        config.attributes["connection"] = conn
        command.downgrade(config, "0004")
        assert not {"user_credential", "user_settings", "saved_search"}.intersection(
            sa.inspect(conn).get_table_names()
        )
        assert get_user(conn, "a") == user
        assert conn.scalar(sa.select(t.aggregate_stat.c.counts)) == {"jobs": 3}


def test_account_keys_and_crud_are_scoped(engine):
    with engine.begin() as conn:
        a, b = [
            accounts.put_credential(conn, get_or_create_user(conn, name, AT), "synthetic-hash")
            for name in ("a", "b")
        ]
        accounts.put_settings(conn, a, SETTINGS)
        item = accounts.create_search(conn, a, DATA, AT)
        new = accounts.create_search(conn, a, DATA, AT + timedelta(seconds=1))
        assert accounts.list_searches(conn, a, 1, 0) == [new]
        assert accounts.list_searches(conn, a, 1, 1) == [item]
        alternate = DATA.model_copy(update={"name": "Other"})
        key = item.saved_search_id
        for wrong in (b, a.model_copy(update={"user_id": b.user_id})):
            assert accounts.get_settings(conn, wrong) is None
            assert accounts.list_searches(conn, wrong, 10, 0) == []
            assert accounts.get_search(conn, wrong, key) is None
            assert accounts.update_search(conn, wrong, key, alternate) is None
            assert not accounts.delete_search(conn, wrong, key)
        assert accounts.get_search(conn, a, key) == item
        assert accounts.get_settings(conn, a) == SETTINGS
        # Existing users have a composite key. A JWT subject must resolve to only one login.
        conn.execute(t.app_user.insert().values(owner="c", user_id=a.user_id, created_at=AT))
        for statement in (
            t.user_credential.insert().values(
                owner="c", user_id=a.user_id, password_hash="synthetic-hash"
            ),
            t.user_credential.update()
            .where(t.user_credential.c.owner == "a")
            .values(user_id=uuid4()),
            t.user_settings.update().values(user_id=b.user_id),
            t.saved_search.update().values(user_id=b.user_id),
        ):
            with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
                conn.execute(statement)


def test_least_privilege_for_account_tables(engine):
    api, worker = ("test_" + uuid4().hex for _ in range(2))
    with engine.connect() as conn:
        if not conn.scalar(
            sa.text("select rolcreaterole or rolsuper from pg_roles where rolname=current_user")
        ):
            pytest.skip("requires transactional NOLOGIN role setup")
        for role in (api, worker):
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN")
        user = get_or_create_user(conn, "a", AT)
        account = accounts.put_credential(conn, user, "synthetic-hash")
        grant_service_access(conn, api, worker)
        conn.exec_driver_sql(f"SET LOCAL ROLE {api}")
        assert accounts.get_credential(conn, "a") == (account, "synthetic-hash")
        assert accounts.get_account(conn, user.user_id) == account
        accounts.put_settings(conn, account, Settings())
        accounts.put_settings(conn, account, SETTINGS)
        assert accounts.get_settings(conn, account) == SETTINGS
        saved = accounts.create_search(conn, account, DATA, AT)
        key = saved.saved_search_id
        replacement = DATA.model_copy(update={"name": "Changed"})
        updated = accounts.update_search(conn, account, key, replacement)
        assert updated == saved.model_copy(update={"name": "Changed"})
        assert accounts.delete_search(conn, account, key)
        assert accounts.list_searches(conn, account, 10, 0) == []
        for forbidden in (
            t.user_credential.insert().values(owner="b", user_id=uuid4(), password_hash="invalid"),
            t.user_credential.update().values(password_hash="invalid"),
            t.user_credential.delete(),
            t.saved_search.update().values(owner="b"),
            t.user_settings.update().values(user_id=uuid4()),
        ):
            with pytest.raises(sa.exc.ProgrammingError), conn.begin_nested():
                conn.execute(forbidden)
        conn.exec_driver_sql(f"SET LOCAL ROLE {worker}")
        for table in (t.user_credential, t.user_settings, t.saved_search):
            assert not conn.scalar(
                sa.text("SELECT has_table_privilege(:name, 'SELECT, INSERT, UPDATE, DELETE')"),
                {"name": table.name},
            )
            with pytest.raises(sa.exc.ProgrammingError), conn.begin_nested():
                conn.execute(sa.select(table))
        conn.rollback()

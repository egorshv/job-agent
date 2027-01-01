from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from search_engine.storage import migrate
from search_engine.storage import tables as t
from search_engine.storage.access import grant_service_access
from search_engine.storage.users import get_or_create_user

pytestmark = pytest.mark.postgres


def test_schema_from_zero_then_repeat(blank_engine):
    assert not sa.inspect(blank_engine).get_table_names()
    migrate(blank_engine, "0001")
    assert "witness_at" not in {
        c["name"] for c in sa.inspect(blank_engine).get_columns("snapshot_member")
    }
    migrate(blank_engine)
    migrate(blank_engine)
    with blank_engine.begin() as conn:
        assert compare_metadata(MigrationContext.configure(conn), t.metadata) == []
        assert conn.scalar(sa.text("select version_num from alembic_version")) == "0005"
        with pytest.raises(ValueError):
            grant_service_access(conn, "same", "same")
        with pytest.raises(ValueError):
            grant_service_access(conn, conn.scalar(sa.text("select current_user")), "another")


def test_owner_isolation_and_key_uniqueness(engine):
    owner_a, owner_b = uuid4(), uuid4()
    at = datetime.now(UTC)
    with engine.begin() as conn:
        for owner, job in (("a", owner_a), ("b", owner_b)):
            user = get_or_create_user(conn, owner, at)
            conn.execute(t.job.insert().values(owner=owner, job_id=job))
            conn.execute(
                t.identity_key.insert().values(
                    owner=owner, namespace="ats", external_key="01", job_id=job
                )
            )
            conn.execute(
                t.search_run.insert().values(
                    owner=owner,
                    user_id=user.user_id,
                    request={},
                    normalized={},
                    mode="local",
                    created_at=at,
                    idempotency_key="same",
                )
            )
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(
                t.identity_key.insert().values(
                    owner="a", namespace="ats", external_key="01", job_id=owner_a
                )
            )
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(
                t.identity_key.insert().values(
                    owner="a", namespace="other", external_key="03", job_id=owner_b
                )
            )
        assert conn.scalar(sa.select(sa.func.count()).select_from(t.search_run)) == 2

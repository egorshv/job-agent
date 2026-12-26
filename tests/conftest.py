import os
from uuid import uuid4

import pytest
import sqlalchemy as sa

from search_engine.storage import migrate


@pytest.fixture
def blank_engine():
    """Only create and drop a fresh private schema in an explicit local test DB."""
    url = os.getenv("SEARCH_TEST_DATABASE_URL")
    if not url:
        pytest.skip("missing SEARCH_TEST_DATABASE_URL")
    dsn = sa.make_url(url)
    if (
        dsn.host not in ("127.0.0.1", "::1")
        or not (dsn.database or "").startswith("se_test_")
        or dsn.query
    ):
        pytest.fail("expected dedicated loopback se_test_* database")
    schema = "test_" + uuid4().hex
    admin = sa.create_engine(dsn, hide_parameters=True)
    with admin.begin() as conn:
        conn.execute(sa.schema.CreateSchema(schema))
    engine = sa.create_engine(
        dsn, connect_args={"options": f"-csearch_path={schema}"}, hide_parameters=True
    )
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
        admin.dispose()


@pytest.fixture
def engine(blank_engine):
    migrate(blank_engine)
    return blank_engine

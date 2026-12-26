"""One-shot administrator. Only this process sees the database owner secret and ledger."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from psycopg import sql
from sqlalchemy import create_engine, make_url, text

from search_engine.ports import Route
from search_engine.storage import migrate
from search_engine.storage.access import grant_service_access
from search_engine.storage.lifecycle import reconcile_restore

ROOT = Path("/run/secrets")


def dsn(role):
    url = make_url((ROOT / f"db_{role}_url").read_text().strip())
    expected = "postgres" if role == "owner" else "search_" + role
    if url.host != "db" or url.database != "search" or url.username != expected or not url.password:
        raise ValueError("invalid service configuration")
    return url


def provision():
    journal = json.loads((ROOT / "revocations").read_text())
    if (
        set(journal) != {"owner", "routes"}
        or journal["owner"] != "local"
        or not isinstance(journal["routes"], list)
    ):
        raise ValueError("invalid revocation journal")
    ledger = tuple(Route.model_validate(row) for row in journal["routes"])
    engine = create_engine(dsn("owner"), hide_parameters=True)
    migrate(engine)
    with engine.begin() as conn:
        for service in ("api", "worker"):
            url = dsn(service)
            name = sql.Identifier(url.username)
            with conn.connection.driver_connection.cursor() as cursor:
                cursor.execute("select 1 from pg_roles where rolname=%s", (url.username,))
                if not cursor.fetchone():
                    cursor.execute(sql.SQL("CREATE ROLE {} LOGIN").format(name))
                cursor.execute(
                    sql.SQL("ALTER ROLE {} PASSWORD {}").format(name, sql.Literal(url.password))
                )
        grant_service_access(conn, "search_api", "search_worker")
    reconcile_restore(engine, "local", ledger, datetime.now(UTC))
    print("migrations, roles and revocations applied")


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["ready"]:
            with create_engine(dsn("worker"), hide_parameters=True).connect() as conn:
                conn.execute(text("select 1 from task limit 0"))
        else:
            provision()
    except Exception as exc:  # noqa: BLE001 - never log the original connection error
        # SQL text or an exception chain may include service credentials.
        raise SystemExit("database setup failed: " + type(exc).__name__) from None

"""Restrict a dedicated schema to two pre-provisioned roles. Recipients have no SQL role."""

from sqlalchemy import Connection, text

from .tables import metadata


def grant_service_access(conn: Connection, api_role: str, worker_role: str) -> None:
    """Apply as database owner. Never accept role names from a request."""
    if not api_role or not worker_role or api_role == worker_role:
        raise ValueError("two different service roles are required")
    quote = conn.dialect.identifier_preparer.quote_identifier
    schema = quote(conn.scalar(text("select current_schema()")))
    for name in (api_role, worker_role):
        safe = conn.scalar(
            text("""
          select not (rolsuper or rolcreaterole or rolcreatedb or rolbypassrls or
                      rolname = current_user)
          from pg_roles where rolname=:name
        """),
            {"name": name},
        )
        if not safe:
            raise ValueError("expected unprivileged service role")
    api, worker = quote(api_role), quote(worker_role)
    conn.exec_driver_sql(f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC, {api}, {worker}")
    conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {api}, {worker}")
    tables = ", ".join(quote(name) for name in metadata.tables)
    conn.exec_driver_sql(f"REVOKE ALL ON {tables} FROM PUBLIC, {api}, {worker}")
    private = {"user_credential", "user_settings", "saved_search"}
    work = ", ".join(quote(name) for name in metadata.tables if name not in private)
    conn.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {work} TO {worker}")
    conn.exec_driver_sql(
        f"REVOKE INSERT, UPDATE, DELETE ON app_user, provider_route, policy_revision FROM {worker}"
    )
    conn.exec_driver_sql(
        f"GRANT SELECT ON app_user, search_run, run_provider, run_ingest, search_result,"
        f" match_evidence, snapshot, snapshot_member, observation, provider_route,"
        f" policy_revision, revocation,"
        f" checkpoint, job_link, task TO {api}"
    )
    conn.exec_driver_sql(f"GRANT INSERT ON search_run, task, policy_audit TO {api}")
    conn.exec_driver_sql(f"GRANT INSERT (owner, created_at) ON app_user TO {api}")
    conn.exec_driver_sql(f"GRANT SELECT ON user_credential TO {api}")
    conn.exec_driver_sql(
        f"GRANT SELECT, INSERT, UPDATE (refresh_mode, page_size) ON user_settings TO {api}"
    )
    conn.exec_driver_sql(
        f"GRANT SELECT, INSERT (owner, user_id, name, request, created_at),"
        f" UPDATE (name, request), DELETE ON saved_search TO {api}"
    )

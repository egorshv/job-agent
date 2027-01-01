"""SQLAlchemy Core schema. Foreign keys include owner at every boundary."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

metadata = sa.MetaData()
UUID = sa.Uuid
UTC = sa.DateTime(timezone=True)
TEXT = sa.Text


def col(name, kind=TEXT, *, key=False, optional=False, default=None):
    return sa.Column(name, kind, nullable=optional, primary_key=key, server_default=default)


def table(name, *columns):
    return sa.Table(name, metadata, col("owner", key=True), *columns)


def ref(parent, field, target=None, *, ondelete="CASCADE"):
    return sa.ForeignKeyConstraint(
        ["owner", field], [f"{parent}.owner", f"{parent}.{target or field}"], ondelete=ondelete
    )


def pk(name):
    return col(name, UUID, key=True, default=sa.text("gen_random_uuid()"))


def obj(name):
    return col(name, JSONB, default=sa.text("'{}'::jsonb"))


def array(name):
    return col(name, JSONB, default=sa.text("'[]'::jsonb"))


app_user = table(
    "app_user",
    pk("user_id"),
    col("created_at", UTC),
    sa.UniqueConstraint("owner"),
    sa.CheckConstraint("owner ~ '[^[:space:]]'"),
)
user_credential = table(
    "user_credential",
    col("user_id", UUID, key=True),
    col("password_hash"),
    col("version", UUID, default=sa.text("gen_random_uuid()")),
    sa.UniqueConstraint("user_id"),
    sa.CheckConstraint("password_hash <> ''"),
    ref("app_user", "user_id", ondelete="RESTRICT"),
)
user_settings = table(
    "user_settings",
    col("user_id", UUID, key=True),
    col("refresh_mode"),
    col("page_size", sa.Integer),
    sa.CheckConstraint("refresh_mode IN ('auto', 'local', 'fresh')"),
    sa.CheckConstraint("page_size BETWEEN 1 AND 100"),
    ref("app_user", "user_id", ondelete="RESTRICT"),
)
saved_search = table(
    "saved_search",
    col("user_id", UUID),
    pk("saved_search_id"),
    col("name"),
    col("request", JSONB),
    col("created_at", UTC),
    sa.CheckConstraint("length(name) <= 120 AND name ~ '[^[:space:]]'"),
    sa.CheckConstraint("jsonb_typeof(request) = 'object'"),
    ref("app_user", "user_id", ondelete="RESTRICT"),
)
sa.Index(
    "ix_saved_search_list",
    saved_search.c.owner,
    saved_search.c.user_id,
    saved_search.c.created_at.desc(),
    saved_search.c.saved_search_id,
)
provider_route = table(
    "provider_route",
    col("route_id", key=True),
    col("provider_id"),
    col("channel"),
    col("config_revision"),
    col("readiness"),
    array("markets"),
    col("secret_ref", optional=True),
)
policy_revision = table(
    "policy_revision",
    pk("policy_id"),
    col("route_id"),
    col("revision"),
    col("decision"),
    col("operation"),
    col("purpose"),
    col("recipient"),
    col("region"),
    col("valid_from", UTC),
    col("valid_until", UTC),
    col("evidence_ref"),
    array("fields"),
    sa.CheckConstraint("decision IN ('ALLOW','DENY','UNKNOWN') AND valid_until > valid_from"),
    sa.UniqueConstraint(
        "owner", "route_id", "revision", "operation", "purpose", "recipient", "region"
    ),
    ref("provider_route", "route_id"),
)
policy_audit = table(
    "policy_audit",
    pk("audit_id"),
    col("subject"),
    col("route_id"),
    col("revision"),
    col("operation"),
    col("reason"),
    col("at", UTC),
)
revocation = table("revocation", col("route_id", key=True), col("revoked_at", UTC))
purge_task = table(
    "purge_task",
    pk("purge_id"),
    col("route_id"),
    col("due_at", UTC),
    col("done_at", UTC, optional=True),
)
aggregate_stat = table(
    "aggregate_stat",
    pk("stat_id"),
    col("user_id", UUID),
    col("created_at", UTC),
    obj("counts"),
    ref("app_user", "user_id", ondelete="RESTRICT"),
)

task = table(
    "task",
    pk("task_id"),
    col("kind"),
    col("work_key"),
    obj("payload"),
    col("next_at", UTC),
    col("lease_epoch", sa.BigInteger, default="0"),
    col("lease_until", UTC, optional=True),
    col("done_at", UTC, optional=True),
    col("cancelled", sa.Boolean, default="false"),
)
sa.Index(
    "uq_active_work",
    task.c.owner,
    task.c.kind,
    task.c.work_key,
    unique=True,
    postgresql_where=task.c.done_at.is_(None),
)
sa.Index("ix_due_task", task.c.kind, task.c.next_at, postgresql_where=task.c.done_at.is_(None))
ingest_run = table(
    "ingest_run",
    pk("ingest_id"),
    col("route_id"),
    col("scope"),
    col("adapter_version"),
    col("status"),
    col("started_at", UTC),
    col("finished_at", UTC, optional=True),
    obj("facts"),
)
attempt = table(
    "attempt",
    pk("attempt_id"),
    col("ingest_id", UUID),
    col("at", UTC),
    col("fault_code", optional=True),
    ref("ingest_run", "ingest_id"),
)
inbox = table(
    "inbox",
    col("route_id", key=True),
    col("account_ref", key=True),
    col("event_key", key=True),
    col("digest"),
    col("task_id", UUID),
    col("received_at", UTC),
    ref("task", "task_id"),
)
checkpoint = table(
    "checkpoint",
    col("route_id", key=True),
    col("account_ref", key=True),
    col("scope", key=True),
    col("generation", sa.BigInteger, key=True),
    col("revision", sa.BigInteger, default="0"),
    col("cursor", optional=True),
    col("published_at", UTC, optional=True),
)
page_receipt = table(
    "page_receipt",
    col("route_id", key=True),
    col("account_ref", key=True),
    col("delivery_key", key=True),
    col("mapper_version", key=True),
    col("ingest_id", UUID),
    col("digest"),
    obj("facts"),
    array("rejections"),
    col("received_at", UTC),
    ref("ingest_run", "ingest_id"),
)
job = table("job", pk("job_id"))
identity_key = table(
    "identity_key",
    col("namespace", key=True),
    col("external_key", key=True),
    col("job_id", UUID),
    ref("job", "job_id"),
    sa.UniqueConstraint("owner", "job_id", "namespace"),
)
source_listing = table(
    "source_listing",
    pk("listing_id"),
    col("provider_id"),
    col("namespace"),
    col("source_key"),
    sa.UniqueConstraint("owner", "provider_id", "namespace", "source_key"),
)
job_link = table(
    "job_link",
    col("listing_id", UUID, key=True),
    col("job_id", UUID, key=True),
    col("since", UTC),
    col("until", UTC, optional=True),
    col("reason"),
    ref("job", "job_id"),
    ref("source_listing", "listing_id"),
)
sa.Index(
    "uq_current_link",
    job_link.c.owner,
    job_link.c.listing_id,
    unique=True,
    postgresql_where=job_link.c.until.is_(None),
)
observation = table(
    "observation",
    pk("observation_id"),
    col("listing_id", UUID),
    col("job_id", UUID),
    col("route_id"),
    col("ingest_id", UUID),
    col("policy_revision"),
    col("mapper_version"),
    col("delivery_key"),
    col("item_key"),
    col("account_ref"),
    col("scope"),
    col("generation", sa.BigInteger),
    col("content_hash"),
    col("collected_at", UTC),
    col("last_seen_at", UTC),
    col("retain_until", UTC),
    col("valid_until", UTC, optional=True),
    col("superseded_at", UTC, optional=True),
    col("markets", JSONB),
    col("status"),
    obj("body"),
    ref("source_listing", "listing_id"),
    ref("job", "job_id"),
    ref("ingest_run", "ingest_id"),
    sa.UniqueConstraint(
        "owner", "route_id", "account_ref", "delivery_key", "item_key", "mapper_version"
    ),
)
sa.Index(
    "ix_listing_history",
    observation.c.owner,
    observation.c.listing_id,
    observation.c.collected_at.desc(),
)
sa.Index(
    "ix_route_lifetime", observation.c.owner, observation.c.route_id, observation.c.retain_until
)
sa.Index(
    "ix_status_freshness", observation.c.owner, observation.c.status, observation.c.valid_until
)
sa.Index("ix_market", observation.c.markets, postgresql_using="gin")
field_origin = table(
    "field_origin",
    col("observation_id", UUID, key=True),
    col("path", key=True),
    col("rule"),
    ref("observation", "observation_id"),
)

snapshot = table(
    "snapshot",
    pk("snapshot_id"),
    col("as_of", UTC),
    col("expires_at", UTC),
    array("routes"),
    col("generation", sa.BigInteger),
    obj("rules"),
    col("member_count", sa.Integer),
)
sa.Index("ix_snapshot_expiry", snapshot.c.expires_at)
snapshot_member = table(
    "snapshot_member",
    col("snapshot_id", UUID, key=True),
    col("observation_id", UUID, key=True),
    col("job_id", UUID),
    col("witness_at", UTC),
    col("valid_until", UTC, optional=True),
    ref("snapshot", "snapshot_id"),
    ref("observation", "observation_id"),
    ref("job", "job_id"),
)

# The snapshot can expire before run history. This logical ID is checked by the reader.
search_run = table(
    "search_run",
    pk("search_run_id"),
    col("user_id", UUID),
    col("request", JSONB),
    col("normalized", JSONB),
    col("mode"),
    col("snapshot_id", UUID, optional=True),
    col("status", default="QUEUED"),
    col("idempotency_key", optional=True),
    col("fingerprint", optional=True),
    col("created_at", UTC),
    col("started_at", UTC, optional=True),
    col("finished_at", UTC, optional=True),
    col("report", JSONB, optional=True),
    array("warnings"),
    sa.UniqueConstraint("owner", "idempotency_key"),
    ref("app_user", "user_id", ondelete="RESTRICT"),
)
run_provider = table(
    "run_provider",
    col("search_run_id", UUID, key=True),
    col("provider_id", key=True),
    obj("plan"),
    ref("search_run", "search_run_id"),
)
run_ingest = table(
    "run_ingest",
    col("search_run_id", UUID, key=True),
    col("ingest_id", UUID, key=True),
    ref("search_run", "search_run_id"),
    ref("ingest_run", "ingest_id"),
)
match_evidence = table(
    "match_evidence",
    col("search_run_id", UUID, key=True),
    col("observation_id", UUID, key=True),
    col("job_id", UUID),
    col("reason"),
    array("matched_keywords"),
    array("excluded_keywords"),
    ref("search_run", "search_run_id"),
    ref("observation", "observation_id"),
    ref("job", "job_id"),
)
search_result = table(
    "search_result",
    col("search_run_id", UUID, key=True),
    col("job_id", UUID, key=True),
    col("representative", UUID),
    array("references"),
    col("title_conflict", sa.Boolean, default="false"),
    ref("search_run", "search_run_id"),
    ref("job", "job_id"),
    ref("observation", "representative", "observation_id"),
)

# Account debits are shared by primary and fallback routes using the same key.
quota_debit = table(
    "quota_debit",
    col("budget_key", key=True),
    col("window_seconds", sa.Integer, key=True),
    col("charged_at", UTC, key=True),
    col("units", sa.Integer),
    sa.CheckConstraint("units > 0 AND window_seconds > 0"),
)
schedule = table(
    "schedule",
    col("route_id", key=True),
    col("account_ref", key=True),
    col("scope", key=True),
    col("interval_seconds", sa.Integer),
    col("next_at", UTC),
    col("active_id", UUID, optional=True),
    col("last_success", UTC, optional=True),
    col("missed", sa.Integer, default="0"),
    col("schema_errors", sa.Integer, default="0"),
    sa.CheckConstraint("interval_seconds > 0 AND missed >= 0 AND schema_errors >= 0"),
)
sa.Index("ix_schedule_next_at", schedule.c.next_at)

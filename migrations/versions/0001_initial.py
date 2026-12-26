"""Initial owner-scoped database. Frozen SQL generated from the v1 model."""

from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("""
    CREATE TABLE provider_route (
        owner TEXT NOT NULL,
        route_id TEXT NOT NULL,
        provider_id TEXT NOT NULL,
        channel TEXT NOT NULL,
        config_revision TEXT NOT NULL,
        readiness TEXT NOT NULL,
        markets JSONB DEFAULT '[]'::jsonb NOT NULL,
        secret_ref TEXT,
        PRIMARY KEY (owner, route_id)
    )
    """)
    op.execute("""
    CREATE TABLE policy_audit (
        owner TEXT NOT NULL,
        audit_id UUID DEFAULT gen_random_uuid() NOT NULL,
        subject TEXT NOT NULL,
        route_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        operation TEXT NOT NULL,
        reason TEXT NOT NULL,
        at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (owner, audit_id)
    )
    """)
    op.execute("""
    CREATE TABLE revocation (
        owner TEXT NOT NULL,
        route_id TEXT NOT NULL,
        revoked_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (owner, route_id)
    )
    """)
    op.execute("""
    CREATE TABLE purge_task (
        owner TEXT NOT NULL,
        purge_id UUID DEFAULT gen_random_uuid() NOT NULL,
        route_id TEXT NOT NULL,
        due_at TIMESTAMP WITH TIME ZONE NOT NULL,
        done_at TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (owner, purge_id)
    )
    """)
    op.execute("""
    CREATE TABLE aggregate_stat (
        owner TEXT NOT NULL,
        stat_id UUID DEFAULT gen_random_uuid() NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        counts JSONB DEFAULT '{}'::jsonb NOT NULL,
        PRIMARY KEY (owner, stat_id)
    )
    """)
    op.execute("""
    CREATE TABLE task (
        owner TEXT NOT NULL,
        task_id UUID DEFAULT gen_random_uuid() NOT NULL,
        kind TEXT NOT NULL,
        work_key TEXT NOT NULL,
        payload JSONB DEFAULT '{}'::jsonb NOT NULL,
        next_at TIMESTAMP WITH TIME ZONE NOT NULL,
        lease_epoch BIGINT DEFAULT '0' NOT NULL,
        lease_until TIMESTAMP WITH TIME ZONE,
        done_at TIMESTAMP WITH TIME ZONE,
        cancelled BOOLEAN DEFAULT 'false' NOT NULL,
        PRIMARY KEY (owner, task_id)
    )
    """)
    op.execute("""
    CREATE UNIQUE INDEX uq_active_work ON task (owner, kind, work_key) WHERE done_at IS NULL
    """)
    op.execute("""
    CREATE INDEX ix_due_task ON task (kind, next_at) WHERE done_at IS NULL
    """)
    op.execute("""
    CREATE TABLE ingest_run (
        owner TEXT NOT NULL,
        ingest_id UUID DEFAULT gen_random_uuid() NOT NULL,
        route_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        adapter_version TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at TIMESTAMP WITH TIME ZONE NOT NULL,
        finished_at TIMESTAMP WITH TIME ZONE,
        facts JSONB DEFAULT '{}'::jsonb NOT NULL,
        PRIMARY KEY (owner, ingest_id)
    )
    """)
    op.execute("""
    CREATE TABLE checkpoint (
        owner TEXT NOT NULL,
        route_id TEXT NOT NULL,
        account_ref TEXT NOT NULL,
        scope TEXT NOT NULL,
        generation BIGINT NOT NULL,
        revision BIGINT DEFAULT '0' NOT NULL,
        cursor TEXT,
        published_at TIMESTAMP WITH TIME ZONE,
        PRIMARY KEY (owner, route_id, account_ref, scope, generation)
    )
    """)
    op.execute("""
    CREATE TABLE job (
        owner TEXT NOT NULL,
        job_id UUID DEFAULT gen_random_uuid() NOT NULL,
        PRIMARY KEY (owner, job_id)
    )
    """)
    op.execute("""
    CREATE TABLE source_listing (
        owner TEXT NOT NULL,
        listing_id UUID DEFAULT gen_random_uuid() NOT NULL,
        provider_id TEXT NOT NULL,
        namespace TEXT NOT NULL,
        source_key TEXT NOT NULL,
        PRIMARY KEY (owner, listing_id),
        UNIQUE (owner, provider_id, namespace, source_key)
    )
    """)
    op.execute("""
    CREATE TABLE snapshot (
        owner TEXT NOT NULL,
        snapshot_id UUID DEFAULT gen_random_uuid() NOT NULL,
        as_of TIMESTAMP WITH TIME ZONE NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        routes JSONB DEFAULT '[]'::jsonb NOT NULL,
        generation BIGINT NOT NULL,
        rules JSONB DEFAULT '{}'::jsonb NOT NULL,
        member_count INTEGER NOT NULL,
        PRIMARY KEY (owner, snapshot_id)
    )
    """)
    op.execute("""
    CREATE INDEX ix_snapshot_expiry ON snapshot (expires_at)
    """)
    op.execute("""
    CREATE TABLE search_run (
        owner TEXT NOT NULL,
        search_run_id UUID DEFAULT gen_random_uuid() NOT NULL,
        request JSONB NOT NULL,
        normalized JSONB NOT NULL,
        mode TEXT NOT NULL,
        snapshot_id UUID,
        status TEXT DEFAULT 'QUEUED' NOT NULL,
        idempotency_key TEXT,
        fingerprint TEXT,
        created_at TIMESTAMP WITH TIME ZONE NOT NULL,
        started_at TIMESTAMP WITH TIME ZONE,
        finished_at TIMESTAMP WITH TIME ZONE,
        report JSONB,
        warnings JSONB DEFAULT '[]'::jsonb NOT NULL,
        PRIMARY KEY (owner, search_run_id),
        UNIQUE (owner, idempotency_key)
    )
    """)
    op.execute("""
    CREATE TABLE policy_revision (
        owner TEXT NOT NULL,
        policy_id UUID DEFAULT gen_random_uuid() NOT NULL,
        route_id TEXT NOT NULL,
        revision TEXT NOT NULL,
        decision TEXT NOT NULL,
        operation TEXT NOT NULL,
        purpose TEXT NOT NULL,
        recipient TEXT NOT NULL,
        region TEXT NOT NULL,
        valid_from TIMESTAMP WITH TIME ZONE NOT NULL,
        valid_until TIMESTAMP WITH TIME ZONE NOT NULL,
        evidence_ref TEXT NOT NULL,
        fields JSONB DEFAULT '[]'::jsonb NOT NULL,
        PRIMARY KEY (owner, policy_id),
        CHECK (decision IN ('ALLOW','DENY','UNKNOWN') AND valid_until > valid_from),
        UNIQUE (owner, route_id, revision, operation, purpose, recipient, region),
        FOREIGN KEY(owner, route_id) REFERENCES provider_route (owner, route_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE attempt (
        owner TEXT NOT NULL,
        attempt_id UUID DEFAULT gen_random_uuid() NOT NULL,
        ingest_id UUID NOT NULL,
        at TIMESTAMP WITH TIME ZONE NOT NULL,
        fault_code TEXT,
        PRIMARY KEY (owner, attempt_id),
        FOREIGN KEY(owner, ingest_id) REFERENCES ingest_run (owner, ingest_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE inbox (
        owner TEXT NOT NULL,
        route_id TEXT NOT NULL,
        account_ref TEXT NOT NULL,
        event_key TEXT NOT NULL,
        digest TEXT NOT NULL,
        task_id UUID NOT NULL,
        received_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (owner, route_id, account_ref, event_key),
        FOREIGN KEY(owner, task_id) REFERENCES task (owner, task_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE page_receipt (
        owner TEXT NOT NULL,
        route_id TEXT NOT NULL,
        account_ref TEXT NOT NULL,
        delivery_key TEXT NOT NULL,
        mapper_version TEXT NOT NULL,
        ingest_id UUID NOT NULL,
        digest TEXT NOT NULL,
        facts JSONB DEFAULT '{}'::jsonb NOT NULL,
        rejections JSONB DEFAULT '[]'::jsonb NOT NULL,
        received_at TIMESTAMP WITH TIME ZONE NOT NULL,
        PRIMARY KEY (owner, route_id, account_ref, delivery_key, mapper_version),
        FOREIGN KEY(owner, ingest_id) REFERENCES ingest_run (owner, ingest_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE identity_key (
        owner TEXT NOT NULL,
        namespace TEXT NOT NULL,
        external_key TEXT NOT NULL,
        job_id UUID NOT NULL,
        PRIMARY KEY (owner, namespace, external_key),
        FOREIGN KEY(owner, job_id) REFERENCES job (owner, job_id) ON DELETE CASCADE,
        UNIQUE (owner, job_id, namespace)
    )
    """)
    op.execute("""
    CREATE TABLE job_link (
        owner TEXT NOT NULL,
        listing_id UUID NOT NULL,
        job_id UUID NOT NULL,
        since TIMESTAMP WITH TIME ZONE NOT NULL,
        until TIMESTAMP WITH TIME ZONE,
        reason TEXT NOT NULL,
        PRIMARY KEY (owner, listing_id, job_id),
        FOREIGN KEY(owner, job_id) REFERENCES job (owner, job_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, listing_id) REFERENCES source_listing (owner, listing_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE UNIQUE INDEX uq_current_link ON job_link (owner, listing_id) WHERE until IS NULL
    """)
    op.execute("""
    CREATE TABLE observation (
        owner TEXT NOT NULL,
        observation_id UUID DEFAULT gen_random_uuid() NOT NULL,
        listing_id UUID NOT NULL,
        job_id UUID NOT NULL,
        route_id TEXT NOT NULL,
        ingest_id UUID NOT NULL,
        policy_revision TEXT NOT NULL,
        mapper_version TEXT NOT NULL,
        delivery_key TEXT NOT NULL,
        item_key TEXT NOT NULL,
        account_ref TEXT NOT NULL,
        scope TEXT NOT NULL,
        generation BIGINT NOT NULL,
        content_hash TEXT NOT NULL,
        collected_at TIMESTAMP WITH TIME ZONE NOT NULL,
        last_seen_at TIMESTAMP WITH TIME ZONE NOT NULL,
        retain_until TIMESTAMP WITH TIME ZONE NOT NULL,
        valid_until TIMESTAMP WITH TIME ZONE,
        superseded_at TIMESTAMP WITH TIME ZONE,
        markets JSONB NOT NULL,
        status TEXT NOT NULL,
        body JSONB DEFAULT '{}'::jsonb NOT NULL,
        PRIMARY KEY (owner, observation_id),
        FOREIGN KEY(owner, listing_id) REFERENCES source_listing (owner, listing_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, job_id) REFERENCES job (owner, job_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, ingest_id) REFERENCES ingest_run (owner, ingest_id) ON DELETE CASCADE,
        UNIQUE (owner, route_id, account_ref, delivery_key, item_key, mapper_version)
    )
    """)
    op.execute("""
    CREATE INDEX ix_market ON observation USING gin (markets)
    """)
    op.execute("""
    CREATE INDEX ix_listing_history ON observation (owner, listing_id, collected_at DESC)
    """)
    op.execute("""
    CREATE INDEX ix_route_lifetime ON observation (owner, route_id, retain_until)
    """)
    op.execute("""
    CREATE INDEX ix_status_freshness ON observation (owner, status, valid_until)
    """)
    op.execute("""
    CREATE TABLE run_provider (
        owner TEXT NOT NULL,
        search_run_id UUID NOT NULL,
        provider_id TEXT NOT NULL,
        plan JSONB DEFAULT '{}'::jsonb NOT NULL,
        PRIMARY KEY (owner, search_run_id, provider_id),
        FOREIGN KEY(owner, search_run_id) REFERENCES search_run (owner, search_run_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE run_ingest (
        owner TEXT NOT NULL,
        search_run_id UUID NOT NULL,
        ingest_id UUID NOT NULL,
        PRIMARY KEY (owner, search_run_id, ingest_id),
        FOREIGN KEY(owner, search_run_id) REFERENCES search_run (owner, search_run_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, ingest_id) REFERENCES ingest_run (owner, ingest_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE field_origin (
        owner TEXT NOT NULL,
        observation_id UUID NOT NULL,
        path TEXT NOT NULL,
        rule TEXT NOT NULL,
        PRIMARY KEY (owner, observation_id, path),
        FOREIGN KEY(owner, observation_id) REFERENCES observation (owner, observation_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE snapshot_member (
        owner TEXT NOT NULL,
        snapshot_id UUID NOT NULL,
        observation_id UUID NOT NULL,
        job_id UUID NOT NULL,
        PRIMARY KEY (owner, snapshot_id, observation_id),
        FOREIGN KEY(owner, snapshot_id) REFERENCES snapshot (owner, snapshot_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, observation_id) REFERENCES observation (owner, observation_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, job_id) REFERENCES job (owner, job_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE match_evidence (
        owner TEXT NOT NULL,
        search_run_id UUID NOT NULL,
        observation_id UUID NOT NULL,
        job_id UUID NOT NULL,
        reason TEXT NOT NULL,
        matched_keywords JSONB DEFAULT '[]'::jsonb NOT NULL,
        excluded_keywords JSONB DEFAULT '[]'::jsonb NOT NULL,
        PRIMARY KEY (owner, search_run_id, observation_id),
        FOREIGN KEY(owner, search_run_id) REFERENCES search_run (owner, search_run_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, observation_id) REFERENCES observation (owner, observation_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, job_id) REFERENCES job (owner, job_id) ON DELETE CASCADE
    )
    """)
    op.execute("""
    CREATE TABLE search_result (
        owner TEXT NOT NULL,
        search_run_id UUID NOT NULL,
        job_id UUID NOT NULL,
        representative UUID NOT NULL,
        "references" JSONB DEFAULT '[]'::jsonb NOT NULL,
        title_conflict BOOLEAN DEFAULT 'false' NOT NULL,
        PRIMARY KEY (owner, search_run_id, job_id),
        FOREIGN KEY(owner, search_run_id) REFERENCES search_run (owner, search_run_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, job_id) REFERENCES job (owner, job_id) ON DELETE CASCADE,
        FOREIGN KEY(owner, representative) REFERENCES observation (owner, observation_id) ON DELETE CASCADE
    )
    """)


def downgrade():
    op.drop_table("snapshot_member")
    op.drop_table("search_result")
    op.drop_table("match_evidence")
    op.drop_table("field_origin")
    op.drop_table("run_provider")
    op.drop_table("run_ingest")
    op.drop_table("policy_revision")
    op.drop_table("page_receipt")
    op.drop_table("observation")
    op.drop_table("job_link")
    op.drop_table("inbox")
    op.drop_table("identity_key")
    op.drop_table("attempt")
    op.drop_table("task")
    op.drop_table("source_listing")
    op.drop_table("snapshot")
    op.drop_table("search_run")
    op.drop_table("revocation")
    op.drop_table("purge_task")
    op.drop_table("provider_route")
    op.drop_table("policy_audit")
    op.drop_table("job")
    op.drop_table("ingest_run")
    op.drop_table("checkpoint")
    op.drop_table("aggregate_stat")

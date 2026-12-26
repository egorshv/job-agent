"""Shared admission budget and scheduling state."""

from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade():
    op.execute("""
        CREATE TABLE quota_debit (
            owner TEXT NOT NULL,
            budget_key TEXT NOT NULL,
            window_seconds INTEGER NOT NULL,
            charged_at TIMESTAMP WITH TIME ZONE NOT NULL,
            units INTEGER NOT NULL,
            PRIMARY KEY (owner, budget_key, window_seconds, charged_at),
            CHECK (units > 0 AND window_seconds > 0)
        )
    """)
    op.execute("""
        CREATE TABLE schedule (
            owner TEXT NOT NULL,
            route_id TEXT NOT NULL,
            account_ref TEXT NOT NULL,
            scope TEXT NOT NULL,
            interval_seconds INTEGER NOT NULL,
            next_at TIMESTAMP WITH TIME ZONE NOT NULL,
            active_id UUID,
            last_success TIMESTAMP WITH TIME ZONE,
            missed INTEGER DEFAULT '0' NOT NULL,
            schema_errors INTEGER DEFAULT '0' NOT NULL,
            PRIMARY KEY (owner,route_id,account_ref,scope),
            CHECK (interval_seconds > 0 AND missed >= 0 AND schema_errors >= 0)
        )
    """)
    op.create_index("ix_schedule_next_at", "schedule", ["next_at"])


def downgrade():
    op.drop_table("schedule")
    op.drop_table("quota_debit")

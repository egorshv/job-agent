"""Add opt-in account credentials, search preferences and named queries."""

from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade():
    op.execute("""
        CREATE TABLE user_credential (
            owner TEXT NOT NULL,
            user_id UUID NOT NULL UNIQUE,
            password_hash TEXT NOT NULL CHECK (password_hash <> ''),
            version UUID NOT NULL DEFAULT gen_random_uuid(),
            PRIMARY KEY (owner, user_id),
            FOREIGN KEY (owner, user_id) REFERENCES app_user (owner, user_id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE user_settings (
            owner TEXT NOT NULL,
            user_id UUID NOT NULL,
            refresh_mode TEXT NOT NULL CHECK (refresh_mode IN ('auto', 'local', 'fresh')),
            page_size INTEGER NOT NULL CHECK (page_size BETWEEN 1 AND 100),
            PRIMARY KEY (owner, user_id),
            FOREIGN KEY (owner, user_id) REFERENCES app_user (owner, user_id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE TABLE saved_search (
            owner TEXT NOT NULL,
            user_id UUID NOT NULL,
            saved_search_id UUID NOT NULL DEFAULT gen_random_uuid(),
            name TEXT NOT NULL CHECK (length(name) <= 120 AND name ~ '[^[:space:]]'),
            request JSONB NOT NULL CHECK (jsonb_typeof(request) = 'object'),
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (owner, saved_search_id),
            FOREIGN KEY (owner, user_id) REFERENCES app_user (owner, user_id) ON DELETE RESTRICT
        )
    """)
    op.execute("""
        CREATE INDEX ix_saved_search_list
            ON saved_search (owner, user_id, created_at DESC, saved_search_id)
    """)


def downgrade():
    op.drop_table("saved_search")
    op.drop_table("user_settings")
    op.drop_table("user_credential")

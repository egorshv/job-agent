"""Give each search owner a persistent user identity."""

from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade():
    op.execute("""
        CREATE TABLE app_user (
            owner TEXT NOT NULL UNIQUE CHECK (owner ~ '[^[:space:]]'),
            user_id UUID DEFAULT gen_random_uuid() NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (owner, user_id)
        )
    """)
    op.execute("""
        INSERT INTO app_user (owner, created_at)
        SELECT owner, min(created_at)
        FROM (
            SELECT owner, created_at FROM search_run
            UNION ALL
            SELECT owner, created_at FROM aggregate_stat
        ) AS history
        GROUP BY owner
    """)
    for table in ("search_run", "aggregate_stat"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN user_id UUID")
        op.execute(f"""
            UPDATE {table} AS history SET user_id = u.user_id
            FROM app_user AS u WHERE history.owner = u.owner
        """)
        op.execute(f"""
            ALTER TABLE {table}
                ALTER COLUMN user_id SET NOT NULL,
                ADD FOREIGN KEY (owner, user_id) REFERENCES app_user (owner, user_id)
                    ON DELETE RESTRICT
        """)


def downgrade():
    op.execute("ALTER TABLE aggregate_stat DROP COLUMN user_id")
    op.execute("ALTER TABLE search_run DROP COLUMN user_id")
    op.drop_table("app_user")

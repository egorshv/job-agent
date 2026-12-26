"""Freeze witness time separately from the mutable last-seen clock."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade():
    op.execute(
        "ALTER TABLE snapshot_member ADD COLUMN witness_at timestamptz, ADD COLUMN valid_until timestamptz"
    )
    op.execute("""
        UPDATE snapshot_member AS m SET witness_at = o.collected_at, valid_until = o.valid_until
        FROM observation AS o WHERE m.owner = o.owner AND m.observation_id = o.observation_id
    """)
    op.execute("ALTER TABLE snapshot_member ALTER COLUMN witness_at SET NOT NULL")


def downgrade():
    op.execute("ALTER TABLE snapshot_member DROP COLUMN witness_at, DROP COLUMN valid_until")

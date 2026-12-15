"""002 adds source metadata, checkpoints and the unique daily report ledger."""

import os

from backend.accounts.settings import get_install_setting, put_setting
from backend.models import db
from backend.seed import run_seeds
from backend.upgrade_backup import mark_booted, prepare_upgrade
from sqlalchemy import inspect, text

from . import models

REVISION = "002"


def migrate():
    prepare_upgrade()
    with db.engine.connect() as conn:
        if inspect(conn).has_table("app_meta"):
            revision = conn.scalar(text("SELECT value FROM app_meta WHERE key='job_agent_schema'"))
            if revision not in (None, "001", REVISION):
                raise RuntimeError("Unrecognized Job Agent schema. Check the installed revision.")
    with db.lock_timeout_exempt():
        db.create_tables()
        run_seeds()
    with db.SessionLocal() as session:
        if not get_install_setting(session, "dashboard_api_key"):
            key = os.environ.get("INITIAL_API_KEY", "").strip()
            if not key:
                raise RuntimeError("Set INITIAL_API_KEY before starting a new installation")
            put_setting(session, "dashboard_api_key", key)
            session.commit()
    mark_booted()
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE agent_listings ADD COLUMN IF NOT EXISTS attributes JSONB NOT NULL DEFAULT '{}'"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE agent_digests ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1"
            )
        )
        # Profile 001 only supported 00:05. Preserve history, append one new version per account.
        conn.execute(
            text("""
            INSERT INTO agent_profiles (id,account_id,version,criteria,created_at)
            SELECT gen_random_uuid(),account_id,version+1,
                   jsonb_set(criteria,'{report,local_time}','"09:00"'),now()
            FROM (SELECT DISTINCT ON (account_id) * FROM agent_profiles
                  ORDER BY account_id,version DESC) AS latest
            WHERE criteria #>> '{report,local_time}' = '00:05'
            ON CONFLICT (account_id,version) DO NOTHING
        """)
        )
        for model in (
            models.ResumeVersion,
            models.SearchProfile,
            models.Listing,
            models.SourceState,
            models.Digest,
        ):
            conn.execute(model.__table__.select().limit(0))
        conn.execute(
            text(
                "INSERT INTO app_meta(key, value) VALUES ('job_agent_schema', :revision) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value"
            ),
            {"revision": REVISION},
        )

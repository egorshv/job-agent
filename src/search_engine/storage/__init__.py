"""PostgreSQL persistence and versioned Alembic migrations."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

from .snapshots import PostgresStore as PostgresStore


def migrate(engine: Engine, revision: str = "head") -> None:
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[3] / "migrations")
    )
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.upgrade(config, revision)

"""Run inside the caller's transaction. No passwords in the Alembic config."""

from alembic import context

from search_engine.storage.tables import metadata

context.configure(connection=context.config.attributes["connection"], target_metadata=metadata)
with context.begin_transaction():
    context.run_migrations()

"""Optional persistent audit sink for the single-owner deployment.

Use a separate pool so a rejected operation can be logged even if the caller's
transaction rolls back. An unavailable sink must not silently authorize work.
"""

from sqlalchemy import Engine

from search_engine.storage.tables import policy_audit

from . import Audit


class PostgresAudit:
    def __init__(self, engine: Engine, owner: str):
        self.engine = engine
        self.owner = owner

    def __call__(self, event: Audit):
        with self.engine.begin() as conn:
            conn.execute(
                policy_audit.insert()
                .inline()
                .values(
                    owner=self.owner,
                    subject=event.subject,
                    at=event.at,
                    route_id=f"{event.provider}:{event.channel}:{event.revision}",
                    revision=event.revision,
                    operation=event.operation,
                    reason=event.reason,
                )
            )

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from search_engine.policy import Grant, Policy
from search_engine.policy.audit import PostgresAudit
from search_engine.ports import Route
from search_engine.storage.tables import policy_audit


@pytest.mark.postgres
def test_decisions_survive_caller_rollback(engine):
    route = Route(provider_id="P14", channel="XML", policy_revision="v2")
    at = datetime.now(UTC)
    grant = Grant(
        owner="test",
        route=route,
        operation="deliver",
        operator="local",
        territory="local",
        purpose="LOCAL_DOWNSTREAM",
        recipient="internal-consumer",
        basis="fixture-private",
        verdict="ALLOW",
        start=at,
        end=at + timedelta(days=1),
    )
    policy = Policy([grant], sink=PostgresAudit(engine, "test"))
    with engine.connect() as conn:
        with pytest.raises(RuntimeError), conn.begin():
            assert policy.check("test", route, "deliver", at, recipient=grant.recipient).allowed
            policy.revoke("test", route, "deliver")
            assert not policy.check("test", route, "deliver", at, recipient=grant.recipient).allowed
            raise RuntimeError("user transaction cancelled")
        rows = conn.execute(select(policy_audit)).all()
    assert len(rows) == 2
    assert {r.reason for r in rows} == {"ALLOW", "REVOKED"}
    assert {r.route_id for r in rows} == {"P14:XML:v2"}
    assert grant.recipient not in str(rows) and grant.basis not in str(rows)


def test_audit_failure_is_not_an_authorization():
    def failed(event):
        raise RuntimeError("audit unavailable")

    with pytest.raises(RuntimeError, match="audit unavailable"):
        Policy(sink=failed).check(
            "o",
            Route(provider_id="P14", channel="XML", policy_revision="v1"),
            "fetch",
            datetime.now(UTC),
        )

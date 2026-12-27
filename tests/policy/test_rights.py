from datetime import UTC, datetime, timedelta

import pytest

from search_engine.policy import Grant, Policy
from search_engine.ports import Route, SnapshotGone
from search_engine.ports.memory import MemoryStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)
XML = Route(provider_id="P14", channel="XML", policy_revision="1")
REST = Route(provider_id="P12", channel="REST", policy_revision="2")


def grant(**options):
    return Grant(
        **(
            {
                "owner": "one",
                "route": XML,
                "operation": "search",
                "operator": "local",
                "territory": "local",
                "purpose": "LOCAL_SEARCH",
                "basis": "test",
                "verdict": "ALLOW",
                "start": NOW,
                "end": NOW + timedelta(hours=1),
            }
            | options
        )
    )


def test_off_and_no_implicit_expansion():
    policy = Policy()
    for i in range(1, 16):
        for op in ("fetch", "process", "store", "search", "deliver"):
            assert not policy.check(
                "one", Route(provider_id=f"P{i:02}", channel="REST", policy_revision="1"), op, NOW
            ).allowed
    assert len(policy.audit) == 75
    with pytest.raises(ValueError):
        grant(basis=" ")
    with pytest.raises(ValueError):
        grant(operation="deliver")
    with pytest.raises(ValueError):
        Policy([grant(), grant()])
    for verdict in ("DENY", "UNKNOWN"):
        assert not Policy([grant(verdict=verdict)]).check("one", XML, "search", NOW).allowed


def test_scope_and_expiration():
    policy = Policy([grant()])
    assert policy.check("one", XML, "search", NOW).allowed
    assert not policy.check("one", XML, "fetch", NOW).allowed
    assert not policy.check("one", XML, "search", NOW, fields=frozenset({"company_name"})).allowed
    assert not policy.check("two", XML, "search", NOW).allowed
    assert not policy.check(
        "one", XML.model_copy(update={"policy_revision": "2"}), "search", NOW
    ).allowed
    for changes in ({"operator": "other"}, {"territory": "foreign"}):
        assert not Policy([grant()], **changes).check("one", XML, "search", NOW).allowed
    store = MemoryStore()
    snap = store.capture("one", (XML,), NOW, policy)
    assert snap.expires_at == NOW + timedelta(hours=1)
    for t in (NOW - timedelta(seconds=1), snap.expires_at):
        assert not policy.check("one", XML, "search", t).allowed
    with pytest.raises(SnapshotGone):
        store.read("one", snap.snapshot_id, snap.expires_at, policy)


def test_recheck_at_boundaries():
    p = Policy.synthetic("one", [XML, REST], NOW)
    assert p.check("one", XML, "fetch", NOW).allowed
    p.revoke("one", XML, "store")
    assert not p.check("one", XML, "store", NOW).allowed
    assert not p.check("one", XML, "deliver", NOW, recipient="unknown").allowed
    assert p.check("one", XML, "deliver", NOW, recipient="agent").allowed
    p.revoke("one", XML, "deliver")
    assert p.generation == 3
    assert not p.check("one", XML, "deliver", NOW, recipient="agent").allowed
    assert p.check("one", REST, "deliver", NOW, recipient="agent").allowed
    assert "agent" not in repr(p.audit)


def test_fixture_grants_are_never_live():
    assert Policy.synthetic("test", [XML], NOW).synthetic_only
    assert not Policy().synthetic_only

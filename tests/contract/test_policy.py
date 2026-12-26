"""QA review of LEAD-03. Check grants as seen by a consumer of the snapshot port."""

from datetime import UTC, datetime, timedelta

import pytest

from search_engine.policy import BASE_FIELDS, OPTIONAL, Grant, Policy
from search_engine.ports import Observation, Route, SnapshotGone
from search_engine.ports.memory import MemoryStore

NOW = datetime(2026, 12, 26, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
ROUTE = Route(provider_id="P14", channel="XML", policy_revision="fixture")
BASE_GRANT = {
    "route": ROUTE,
    "owner": "operator-account",
    "operator": "local",
    "territory": "local",
    "basis": "synthetic",
    "verdict": "ALLOW",
    "start": NOW,
    "end": LATER,
}


@pytest.mark.parametrize("field", ["owner", "operator", "territory", "recipient", "basis"])
def test_allow_needs_explicit_identifiers(field):
    data = dict(BASE_GRANT, operation="deliver", purpose="LOCAL_DOWNSTREAM", recipient="agent")
    data[field] = " \t\u00a0"
    with pytest.raises(ValueError):
        Grant(**data)


def test_route_needs_explicit_revision():
    with pytest.raises(ValueError):
        Route(provider_id="P14", channel="XML", policy_revision=" \t\u00a0")


def search_policy(fields):
    grant = Grant(**BASE_GRANT, operation="search", purpose="LOCAL_SEARCH", fields=fields)
    return Policy([grant])


@pytest.fixture
def store():
    observation = Observation(
        route=ROUTE,
        source_key="1",
        job_title="Engineer",
        job_market=("RU",),
        market_reason="EXPLICIT_HIRING_COUNTRY",
        collected_at=NOW,
        retain_until=LATER,
        company_name="Public",
        job_description="restricted",
        source_url="https://example.org/restricted",
        application_url="https://example.org/restricted/apply",
        attribution_url="https://example.org/restricted/attribution",
    )
    return MemoryStore([observation])


@pytest.mark.parametrize("visible", [frozenset(), frozenset({"company_name"})])
def test_capture_respects_field_scope(store, visible):
    policy = search_policy(BASE_FIELDS | visible)
    owner = BASE_GRANT["owner"]
    first = store.capture(owner, (ROUTE,), NOW, policy)
    assert len(first.observations) == 1
    row = first.observations[0]
    assert row.job_title == "Engineer"
    for field in OPTIONAL:
        assert getattr(row, field) == (
            getattr(store.observations[0], field) if field in visible else None
        )
    # Redaction of one view must not mutate the underlying fixture.
    full = store.capture(owner, (ROUTE,), NOW, search_policy(BASE_FIELDS | OPTIONAL))
    assert full.observations[0].job_description == "restricted"


def test_replay_cannot_bypass_narrowed_grant(store):
    owner = BASE_GRANT["owner"]
    full = store.capture(owner, (ROUTE,), NOW, search_policy(BASE_FIELDS | OPTIONAL))
    assert full.observations[0].job_description == "restricted"
    try:
        replay = store.read(owner, full.snapshot_id, NOW, search_policy(BASE_FIELDS))
    except SnapshotGone:
        return  # Refusing to replay is also safe.
    assert "restricted" not in replay.model_dump_json()
    assert replay.observations[0].company_name is None

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from search_engine.policy import Policy
from search_engine.ports import OPTIONAL_FIELDS, Observation, Route, SnapshotGone
from search_engine.search import Engine
from search_engine.storage import PostgresStore
from search_engine.storage import tables as t
from search_engine.storage.cached import CachedStore
from search_engine.storage.ingest import seed
from search_engine.storage.lifecycle import reconcile_restore, revoke

pytestmark = pytest.mark.postgres
AT = datetime(2026, 1, 1, tzinfo=UTC)
ROUTE = Route(provider_id="P03", channel="EMAIL", policy_revision="v1")


@pytest.fixture
def data(engine):
    policy = Policy.synthetic("owner", (ROUTE,), AT)
    row = Observation(
        route=ROUTE,
        source_key="https://example.org/1",
        job_title="Developer",
        job_market=("RU",),
        market_reason="HIRING",
        collected_at=AT,
        valid_until=AT + timedelta(hours=8),
        retain_until=AT + timedelta(days=9),
        company_name="private",
        job_description="private",
        identity_keys=(("ats", "private"),),
        application_url="https://example.org/apply",
        source_url="https://example.org/job",
        attribution_url="https://example.org/credit",
    )
    seed(engine, "owner", [row], AT, policy)
    full = PostgresStore(engine).capture("owner", (ROUTE,), AT, policy)
    return CachedStore(engine), full, policy


def test_one_fill_for_five_clients_and_worker_only_fields(data, monkeypatch):
    store, full, policy = data
    read = PostgresStore.read
    calls = []

    def probe(*args):
        calls.append(1)
        return read(*args)

    monkeypatch.setattr(PostgresStore, "read", probe)
    barrier = Barrier(5, timeout=10)

    def request(_):
        barrier.wait()
        return store.read("owner", full.snapshot_id, AT, policy)

    with ThreadPoolExecutor(max_workers=5) as pool:
        snapshots = list(pool.map(request, range(5)))
    assert len(calls) == 1 and all(item is snapshots[0] for item in snapshots)
    row = snapshots[0].observations[0]
    assert all(getattr(row, key) is None for key in OPTIONAL_FIELDS)
    assert "https:" not in row.model_dump_json() and "private" not in row.model_dump_json()
    query = Engine.normalize({"market": "RU", "title_keywords": ["Developer"]})
    assert Engine.evaluate(query, full) == Engine.evaluate(query, snapshots[0])
    assert store.read("owner", full.snapshot_id, AT + timedelta(seconds=16), policy) == snapshots[0]
    assert len(calls) == 2


@pytest.mark.parametrize(
    "reason",
    [
        "owner",
        "policy",
        "new_policy",
        "restore",
        "durable",
        "expiry",
        "member",
        "row",
        "retain",
        "header",
    ],
)
def test_failure_invalidates_cache(engine, data, reason):
    store, snapshot, policy = data
    sid = snapshot.snapshot_id
    store.read("owner", sid, AT, policy)
    owner = "owner"
    at = AT
    if reason == "owner":
        owner = "other"
    elif reason == "policy":
        policy.revoke(owner, ROUTE, "search")
    elif reason == "new_policy":
        policy = Policy()
    elif reason == "restore":
        reconcile_restore(engine, owner, (ROUTE,), AT)
    elif reason == "expiry":
        at = snapshot.expires_at
    else:
        with engine.begin() as conn:
            if reason == "durable":
                revoke(conn, owner, ROUTE, AT)
            if reason == "member":
                conn.execute(t.snapshot_member.delete())
            if reason == "row":
                conn.execute(t.observation.delete())
            if reason == "retain":
                conn.execute(t.observation.update().values(retain_until=AT))
            if reason == "header":
                conn.execute(t.snapshot.update().values(expires_at=AT))
    with pytest.raises(SnapshotGone):
        store.read(owner, sid, at, policy)
    assert store._slot is None


def test_changed_witness_with_identical_count_forces_fresh_read(engine, data):
    store, snapshot, policy = data
    before = store.read("owner", snapshot.snapshot_id, AT, policy)
    with engine.begin() as conn:
        conn.execute(t.snapshot_member.update().values(valid_until=AT))
    after = store.read("owner", snapshot.snapshot_id, AT, policy)
    assert before.observations[0].valid_until > AT
    assert after.observations[0].valid_until == AT


def test_revocation_during_policy_check_is_seen_on_warm_read(engine, data, monkeypatch):
    store, snapshot, policy = data
    store.read("owner", snapshot.snapshot_id, AT, policy)
    original = policy.check

    def close(*args, **kwargs):
        decision = original(*args, **kwargs)
        with engine.begin() as conn:
            conn.execute(t.snapshot.update().values(expires_at=AT))
        return decision

    monkeypatch.setattr(policy, "check", close)
    with pytest.raises(SnapshotGone):
        store.read("owner", snapshot.snapshot_id, AT, policy)
    assert store._slot is None


def test_active_route_not_required_for_empty_snapshot(engine):
    cached = CachedStore(engine)
    snapshot = cached.capture("owner", (), AT, Policy())
    assert cached.read("owner", snapshot.snapshot_id, AT, Policy()) == snapshot

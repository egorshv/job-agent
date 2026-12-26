from datetime import UTC, datetime, timedelta

import pytest

from search_engine.bootstrap.permits import load_permits
from search_engine.policy import Grant
from search_engine.ports import Route


def test_key_alone_never_enables_a_provider(tmp_path):
    import json

    at = datetime.now(UTC)
    assert load_permits({"HIMALAYAS_API_KEY": "fake"}) is None
    route = Route(provider_id="P12", channel="REST", policy_revision="v1")
    grant = Grant(
        owner="local",
        route=route,
        operation="fetch",
        operator="fixture",
        territory="test",
        purpose="LOCAL_SEARCH",
        basis="test-approval",
        verdict="ALLOW",
        start=at,
        end=at + timedelta(days=1),
    )
    scope = {
        "operator": "fixture",
        "territory": "test",
        "grants": [grant.model_dump(mode="json")],
        "per_minute": 1,
        "per_day": 2,
    }
    path = tmp_path / "approval.json"
    path.write_text(json.dumps(scope))
    env = {"SEARCH_PERMITS_FILE": str(path)}
    permits = load_permits(env)
    assert permits.policy().check("local", route, "fetch", at).allowed
    assert not permits.policy().check("local", route, "store", at).allowed
    for extra in ({"SEARCH_OWNER": "wrong"},):
        with pytest.raises(ValueError, match="Invalid service"):
            load_permits(env | extra)
    for extra in ({"per_minute": 61}, {"grants": scope["grants"] * 2}, {"provider": "P14"}):
        path.write_text(json.dumps(scope | extra))
        with pytest.raises(ValueError, match="Invalid service"):
            load_permits(env)

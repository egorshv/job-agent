"""Exercise the same accounts through HTTP and stateless MCP on a local PostgreSQL."""

import json
from datetime import timedelta
from secrets import token_urlsafe
from uuid import UUID, uuid4

import pytest
from jsonschema import Draft202012Validator

from search_engine.bootstrap.access import set_password
from search_engine.ports.schema import PAGE

pytestmark = pytest.mark.postgres
LOGIN = "/v1/auth/login"
SETTINGS = "/v1/settings"
SAVED = "/v1/saved-searches"
PREFERENCES = {"refresh_mode": "local", "page_size": 1}
MCP = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def login(client, username, password):
    response = client.post(LOGIN, json={"username": username, "password": password})
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    token = response.json()
    assert set(token) == {"access_token", "token_type", "expires_in"}
    assert token["token_type"] == "Bearer" and token["expires_in"] == 1800
    return {"Authorization": "Bearer " + token["access_token"]}


@pytest.fixture
def accounts(day):
    client = day.client
    del client.headers["Authorization"]
    password = token_urlsafe()
    set_password(day.engine, "second", password, day.now)
    return login(client, day.owner, day.password), login(client, "second", password)


def rpc(client, headers, method, params):
    request = {"jsonrpc": "2.0", "id": "request", "method": method, "params": params}
    response = client.post("/mcp", json=request, headers=MCP | headers)
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    envelope = response.json()
    assert envelope["jsonrpc"] == "2.0" and envelope["id"] == "request"
    return envelope["result"]


def call(client, headers, tool, *, error=False, **arguments):
    result = rpc(client, headers, "tools/call", {"name": tool, "arguments": arguments})
    assert result.get("isError", False) is error
    content = result["content"]
    assert len(content) == 1 and content[0]["type"] == "text"
    payload = json.loads(content[0]["text"])
    if error:
        assert set(payload) == {"code", "path"}
    return payload


def test_login_expiry_and_password_rotation(day, accounts):
    client = day.client
    owner, second = accounts
    profile = {"username": day.owner, "user_id": str(day.account.user_id)}
    assert client.get("/v1/me", headers=owner).json() == profile
    assert client.get("/v1/me", headers=second).json()["user_id"] != profile["user_id"]
    password = token_urlsafe()
    for name in (day.owner, "missing"):
        rejected = client.post(LOGIN, json={"username": name, "password": password})
        assert rejected.status_code == 401
        assert password not in rejected.text and "access_token" not in rejected.text

    def denied(headers):
        assert client.get("/v1/me", headers=headers).status_code == 401
        assert client.get(SAVED, headers=headers).status_code == 401
        assert client.put(SETTINGS, json=PREFERENCES, headers=headers).status_code == 401
        assert client.post("/mcp", json=PING, headers=MCP | headers).status_code == 401

    denied({})
    denied({"Authorization": "Bearer " + token_urlsafe()})
    day.now += timedelta(seconds=1799)
    assert client.get("/v1/me", headers=owner).status_code == 200
    day.now += timedelta(seconds=1)
    denied(owner)
    old = login(client, day.owner, day.password)
    set_password(day.engine, day.owner, password, day.now)
    denied(old)
    fresh = login(client, day.owner, password)
    assert client.get("/v1/me", headers=fresh).json() == profile
    assert client.get(SETTINGS, headers=fresh).json()["refresh_mode"] == "auto"


def test_http_settings_saved_searches_and_runs_are_private(day, accounts):
    client = day.client
    owner, second = accounts
    defaults = client.get(SETTINGS, headers=second).json()
    assert client.put(SETTINGS, json=PREFERENCES, headers=owner).json() == PREFERENCES
    assert client.get(SETTINGS, headers=second).json() == defaults
    data = {"name": "Private", "request": day.runs["B"]["request"]}
    for invalid in ({"owner": day.owner}, {"user_id": str(day.account.user_id)}):
        assert client.put(SETTINGS, json=invalid, headers=second).status_code == 422
        assert client.post(SAVED, json=data | invalid, headers=second).status_code == 422
    invalid_query = data | {"request": day.cases["invalid_structure"][0]}
    assert client.post(SAVED, json=invalid_query, headers=owner).status_code == 422
    created = client.post(SAVED, json=data, headers=owner)
    assert created.status_code == 201
    saved = created.json()
    path = SAVED + "/" + saved["saved_search_id"]
    assert set(saved) == {"name", "request", "created_at", "saved_search_id"}
    assert client.get(SAVED, headers=owner).json() == [saved]
    assert client.get(SAVED + "?offset=1", headers=owner).json() == []
    assert client.get(SAVED + "?limit=51", headers=owner).status_code == 422
    assert client.get(SAVED, headers=second).json() == []
    assert client.get(path, headers=second).status_code == 404
    assert (
        client.get(path, headers=second).json()
        == client.get(SAVED + "/" + str(uuid4()), headers=second).json()
    )
    replacement = {"name": "Changed", "request": day.runs["A"]["request"]}
    assert client.put(path, json=replacement, headers=second).status_code == 404
    assert client.post(path + "/run", headers=second).status_code == 404
    assert client.delete(path, headers=second).status_code == 404
    assert client.get(path, headers=owner).json() == saved
    assert not day.service.work_once()
    run = client.post(path + "/run", headers=owner)
    assert run.status_code == 202
    location = run.headers["location"]
    assert client.get(location, headers=second).status_code == 404
    assert client.get(location + "/results", headers=second).status_code == 404
    assert client.put(path, json=replacement, headers=owner).json() == saved | replacement
    assert client.delete(path, headers=owner).status_code == 204
    assert client.get(SAVED, headers=owner).json() == []
    assert client.post(path + "/run", headers=owner).status_code == 404
    state = client.get(location, headers=owner).json()
    assert state["mode"] == "local" and state["request"] == data["request"]


def test_mcp_account_isolation_and_http_interoperability(day, accounts):
    client = day.client
    owner, second = accounts
    initialized = rpc(
        client,
        owner,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "qa", "version": "1"},
        },
    )
    assert initialized["protocolVersion"] == "2025-06-18"
    assert "tools" in initialized["capabilities"]
    notice = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert client.post("/mcp", json=notice, headers=MCP | owner).status_code == 202
    tools = rpc(client, owner, "tools/list", {})["tools"]
    assert {tool["name"] for tool in tools} >= {
        "get_settings",
        "update_settings",
        "list_saved_searches",
        "create_saved_search",
        "get_saved_search",
        "update_saved_search",
        "delete_saved_search",
        "run_saved_search",
        "start_search",
        "get_search_run",
        "get_results",
    }
    for tool in tools:
        schema = tool["inputSchema"]
        Draft202012Validator.check_schema(schema)
        assert not {"owner", "user_id", "role"} & schema.get("properties", {}).keys()

    assert call(client, owner, "update_settings", **PREFERENCES) == PREFERENCES
    assert client.get(SETTINGS, headers=owner).json() == PREFERENCES
    assert call(client, second, "get_settings")["refresh_mode"] == "auto"
    data = {"name": "Private", "request": day.runs["B"]["request"]}
    saved = call(client, owner, "create_saved_search", **data)
    key = {"saved_search_id": saved["saved_search_id"]}
    assert client.get(SAVED, headers=owner).json() == [saved]
    assert call(client, second, "list_saved_searches") == []
    for name in ("get_saved_search", "run_saved_search", "delete_saved_search"):
        call(client, second, name, **key, error=True)
    call(client, second, "update_saved_search", **key, **data, error=True)
    assert call(client, owner, "get_saved_search", **key) == saved
    assert not day.service.work_once()
    changed = data | {"name": "Changed"}
    assert call(client, owner, "update_saved_search", **key, **changed) == saved | changed
    call(client, owner, "delete_saved_search", **key)
    assert client.get(SAVED, headers=owner).json() == []
    args = {"request": data["request"], "mode": "local", "idempotency_key": "same-key"}
    first = call(client, owner, "start_search", **args)
    assert call(client, owner, "start_search", **args) == first
    other = call(client, second, "start_search", **args)
    assert other["search_run_id"] != first["search_run_id"]
    assert client.get(day.path + "/" + other["search_run_id"], headers=owner).status_code == 404


def test_mcp_rechecks_delivery_on_each_page(corpus, accounts):
    day = corpus
    client = day.client
    owner, second = accounts
    client.put(SETTINGS, json=PREFERENCES, headers=owner).raise_for_status()
    query = day.runs["B"]["request"]
    saved = client.post(SAVED, json={"name": "Backend", "request": query}, headers=owner).json()
    run = call(client, owner, "run_saved_search", saved_search_id=saved["saved_search_id"])
    key = {"search_run_id": run["search_run_id"]}
    path = day.path + "/" + key["search_run_id"]
    assert client.get(path, headers=owner).json()["mode"] == "local"
    assert day.service.work_once() and not day.service.ingestion.calls
    assert call(client, owner, "get_search_run", **key) == key | {"status": "COMPLETED"}
    for name in ("get_search_run", "get_results"):
        call(client, second, name, **key, error=True)
    first = call(client, owner, "get_results", **key)
    PAGE.validate(first)
    assert first == client.get(path + "/results", headers=owner).json()
    assert len(first["items"]) == 1
    assert first["report"]["unique_deliverable"] == 5
    cursor = first["next_cursor"]
    assert cursor
    call(client, second, "get_results", **key, cursor=cursor, error=True)
    second_page = call(client, owner, "get_results", **key, cursor=cursor)
    assert UUID(second_page["items"][0]["job_id"]) != UUID(first["items"][0]["job_id"])
    day.policy.revoke(day.owner, day.routes["P12"], "deliver")
    call(client, owner, "get_results", **key, cursor=cursor, error=True)
    restricted = call(client, owner, "get_results", **key)
    assert restricted["report"]["unique_deliverable"] == 2
    assert "P12" not in json.dumps(restricted)

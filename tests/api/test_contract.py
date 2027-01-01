import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import TypeAdapter

from search_engine.api.spec import PAGE, REQUEST, ROOT, spec
from search_engine.ports import Evaluation, Query, Route, Snapshot, SnapshotGone
from search_engine.ports.memory import DenyAll, EmptyRegistry, MemoryStore, NoNetwork


@pytest.mark.parametrize("pid", ["P16", "P17", "P18"])
def test_career_sources_are_local_only(pid):
    from search_engine.stand import Search

    request = Search(market="ALL", title_keywords=["Engineer"], sources=[pid], private_read=True)
    route = Route(provider_id=pid, channel="REST", policy_revision="local")
    assert request.sources == [route.provider_id]
    page = json.loads((ROOT / "result-page.example.json").read_text())
    page["items"][0]["sources"][0]["provider_id"] = pid
    assert not PAGE.is_valid(page)


def test_openapi_resolves_all_references():
    document = spec()
    from search_engine.api import create_app

    actual = {
        (route.path, method.lower())
        for route in create_app(None).routes
        if route.path not in ("/health", "/ready")
        for method in route.methods
    }
    assert actual == {(path, method) for path, ops in document["paths"].items() for method in ops}
    assert document["components"]["securitySchemes"]["jwt"]["bearerFormat"] == "JWT"
    for path, methods in document["paths"].items():
        for op in methods.values():
            expected = [] if path == "/v1/auth/login" else [{"jwt": []}]
            assert op.get("security", document["security"]) == expected

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                current = document
                for segment in node["$ref"].split("/")[1:]:
                    current = current[segment]
                assert current
            for value in node.values():
                resolve(value)
        elif isinstance(node, list):
            for value in node:
                resolve(value)

    resolve(document)
    PAGE.validate(json.loads((ROOT / "result-page.example.json").read_text()))
    assert not REQUEST.is_valid({"market": "RU", "title_keywords": ["C++"], "salary": 1})


def test_local_ports_no_io():
    t = datetime.now(UTC)
    q = Query(market="RU", title_keywords=("Python",))
    policy, store = DenyAll(), MemoryStore()
    route = Route(provider_id="P03", channel="EMAIL", policy_revision="v1")
    plans = EmptyRegistry().plan("x", q, "local", t, policy)
    assert NoNetwork().refresh("x", plans, t, policy) == ()
    with store.transaction():
        snap = store.capture("x", (route,), t, policy)
    assert not snap.observations and not snap.routes
    assert store.read("x", snap.snapshot_id, t, policy) == snap
    with pytest.raises(SnapshotGone):
        store.read("x", snap.snapshot_id, t + timedelta(days=7), policy)
    for dto in (q, snap, Evaluation(evidence=(), results=())):
        assert type(dto).model_validate_json(dto.model_dump_json()) == dto
    assert TypeAdapter(Snapshot).json_schema()


def test_mcp_tool_schemas_resolve_search_terms_and_options():
    from jsonschema import Draft202012Validator

    from search_engine.api.mcp import TOOLS, _tool

    query = {"market": "RU", "title_keywords": ["Engineer"]}
    saved_id = "00000000-0000-4000-8000-000000000001"
    valid = {
        "start_search": {"request": query, "mode": "local"},
        "create_saved_search": {"request": query, "name": "Example"},
        "update_saved_search": {"request": query, "name": "Example", "saved_search_id": saved_id},
        "run_saved_search": {"saved_search_id": saved_id, "mode": "auto"},
    }
    for name, arguments in valid.items():
        schema = _tool(name, *TOOLS[name])["inputSchema"]
        validator = Draft202012Validator(schema)
        validator.validate(arguments)
        assert not validator.is_valid(arguments | {"owner": "someone"})

"""Stateless Streamable HTTP for trusted local MCP clients. JSON responses only."""

import json
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import Field, ValidationError

from search_engine.bootstrap import Problem
from search_engine.bootstrap.accounts import AccountService
from search_engine.ports import InvalidQuery, Mode, Record, SnapshotGone
from search_engine.ports.accounts import SearchInput, Settings
from search_engine.ports.schema import REQUEST

VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")


class Listing(Record):
    limit: int = Field(default=20, ge=1, le=50, strict=True)
    offset: int = Field(default=0, ge=0, le=2147483647, strict=True)


class SavedID(Record):
    saved_search_id: UUID


class Replacement(SavedID, SearchInput):
    pass


class Options(Record):
    mode: Mode | None = None
    idempotency_key: str | None = None


class Start(Options):
    request: dict


class RunSaved(SavedID, Options):
    pass


class RunID(Record):
    search_run_id: UUID


class Results(RunID):
    cursor: str | None = None


# Both discovery and execution use a closed, explicit set of tools and input models.
TOOLS = {
    "get_settings": (Record, "Read your search defaults."),
    "update_settings": (Settings, "Replace your search defaults."),
    "list_saved_searches": (Listing, "List your saved searches, newest first."),
    "get_saved_search": (SavedID, "Read one of your saved searches."),
    "create_saved_search": (SearchInput, "Save a named query without running it."),
    "update_saved_search": (Replacement, "Replace the name and query of your saved search."),
    "delete_saved_search": (SavedID, "Permanently remove one saved query."),
    "start_search": (Start, "Queue a search. Use local mode to avoid provider requests."),
    "run_saved_search": (RunSaved, "Queue your saved query using current settings or mode."),
    "get_search_run": (RunID, "Read the status of your search run."),
    "get_results": (Results, "Read a permitted results page for local use only."),
}


def _tool(name, model, description):
    schema = model.model_json_schema()
    if "request" in schema["properties"]:
        request = REQUEST.schema.copy()
        schema.setdefault("$defs", {}).update(request.pop("$defs"))
        schema["properties"]["request"] = request
    return {"name": name, "description": description, "inputSchema": schema}


def _call(user: AccountService, name, data):
    match name:
        case "get_settings":
            return user.settings
        case "update_settings":
            return user.update_settings(data)
        case "list_saved_searches":
            return user.list_searches(data.limit, data.offset)
        case "get_saved_search":
            return user.get_search(data.saved_search_id)
        case "create_saved_search":
            return user.save_search(data)
        case "update_saved_search":
            value = SearchInput(name=data.name, request=data.request)
            return user.save_search(value, data.saved_search_id)
        case "delete_saved_search":
            user.delete_search(data.saved_search_id)
            return {"deleted": True}
        case "start_search":
            return user.submit(data.request, mode=data.mode, key=data.idempotency_key)
        case "run_saved_search":
            return user.run_saved(data.saved_search_id, mode=data.mode, key=data.idempotency_key)
        case "get_search_run":
            run = user.details(data.search_run_id)
            return {"search_run_id": run.search_run_id, "status": run.status}
        case "get_results":
            return user.results(data.search_run_id, data.cursor)


def check_headers(headers):
    # This server is for native clients only. No browser origin is authorized.
    if "origin" in headers:
        raise Problem(403, "FORBIDDEN")
    versions = headers.getlist("mcp-protocol-version")
    if versions and (len(versions) != 1 or versions[0] not in VERSIONS):
        raise Problem(400, "INVALID_MCP_VERSION")
    if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise Problem(415, "EXPECTED_JSON")


def error(rpc_id, code, message):
    return JSONResponse(
        {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}
    )


def _content(value, *, failed=False):
    text = json.dumps(jsonable_encoder(value), ensure_ascii=False, allow_nan=False)
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def handle(user: AccountService, message):
    if (
        not isinstance(message, dict)
        or message.get("jsonrpc") != "2.0"
        or not isinstance(message.get("method"), str)
        or ("id" in message and type(message["id"]) not in (str, int))
    ):
        return error(None, -32600, "Invalid Request")
    if "id" not in message:
        # Notifications, including initialized, must never execute a mutating tool.
        return Response(status_code=202)
    rpc_id, method = message["id"], message["method"]
    params = message.get("params", {})
    if not isinstance(params, dict):
        return error(rpc_id, -32602, "Invalid params")
    match method:
        case "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return error(rpc_id, -32602, "Invalid params")
            result = {
                "protocolVersion": version if version in VERSIONS else VERSIONS[-1],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "job-agent", "version": "0.1.0"},
            }
        case "ping":
            result = {}
        case "tools/list":
            result = {"tools": [_tool(name, *tool) for name, tool in TOOLS.items()]}
        case "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in TOOLS:
                return error(rpc_id, -32602, "Unknown tool")
            try:
                data = TOOLS[name][0].model_validate(params.get("arguments", {}))
                result = _content(_call(user, name, data))
            except ValidationError:
                result = _content({"code": "INVALID_INPUT", "path": ""}, failed=True)
            except (Problem, InvalidQuery) as exc:
                result = _content({"code": exc.code, "path": exc.path}, failed=True)
            except SnapshotGone:
                result = _content({"code": "SNAPSHOT_GONE", "path": ""}, failed=True)
        case _:
            return error(rpc_id, -32601, "Method not found")
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": result})

"""Generate OpenAPI 3.1 from the approved JSON Schema files. No provider access."""

import json
from uuid import UUID

from search_engine.ports import Query, Record, Status
from search_engine.ports.accounts import Login, Profile, SavedSearch, SearchInput, Settings, Token
from search_engine.ports.schema import PAGE, REQUEST, ROOT

__all__ = ["PAGE", "REQUEST", "ROOT", "Accepted", "RunView", "spec"]


class Accepted(Record):
    search_run_id: UUID
    status: Status


class RunView(Accepted):
    request: dict
    normalized: Query
    mode: str
    snapshot_id: UUID | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    report: dict | None
    warnings: tuple[str, ...]


def spec():
    schemas = {}
    for name, source in [
        ("SearchRequest", REQUEST.schema),
        ("ResultPage", PAGE.schema),
        ("Accepted", Accepted.model_json_schema()),
        ("Run", RunView.model_json_schema()),
        *(
            (model.__name__, model.model_json_schema())
            for model in (Login, Profile, Settings, Token, SearchInput, SavedSearch)
        ),
    ]:
        schema = json.loads(json.dumps(source).replace("#/$defs/", f"#/components/schemas/{name}_"))
        for key, definition in schema.pop("$defs", {}).items():
            schemas[f"{name}_{key}"] = definition
        schemas[name] = schema

    def content(name):
        return {"application/json": {"schema": {"$ref": "#/components/schemas/" + name}}}

    for name in ("SearchInput", "SavedSearch", "Run"):
        schemas[name]["properties"]["request"] = {"$ref": "#/components/schemas/SearchRequest"}
    schemas["SavedSearches"] = {
        "type": "array",
        "items": {"$ref": "#/components/schemas/SavedSearch"},
    }
    schemas["RpcRequest"] = {
        "type": "object",
        "required": ["jsonrpc", "method"],
        "properties": {
            "jsonrpc": {"const": "2.0"},
            "method": {"type": "string"},
            "params": {"type": "object"},
            "id": {"type": ["string", "integer"]},
        },
    }
    schemas["RpcResponse"] = {"type": "object", "required": ["jsonrpc", "id"]}
    schemas["Providers"] = {"type": "array", "items": {"type": "object"}}
    schemas["Error"] = {
        "type": "object",
        "required": ["code", "path"],
        "properties": {"code": {"type": "string"}, "path": {"type": "string"}},
    }
    errors = {
        400: "Invalid JSON",
        401: "Authentication required",
        403: "Operation forbidden",
        404: "Resource unavailable",
        409: "Conflict or pending",
        410: "Gone",
        413: "Body too large",
        415: "Expected application/json",
        422: "Invalid input",
        429: "Budget exceeded",
        503: "Retry later",
    }

    def operation(op_id, name, *codes, body=None, status=200, params=()):
        success = {"description": op_id}
        if name:
            success["content"] = content(name)
        responses = {str(status): success}
        if status == 202:
            success["headers"] = {"Location": {"schema": {"type": "string"}}}
        if body:
            codes = (*codes, 400, 413, 422)
        for error in (401, 403, 429, 503, *codes):
            responses[str(error)] = {"description": errors[error], "content": content("Error")}
        op = {"operationId": op_id, "responses": responses}
        if body:
            op["requestBody"] = {"content": content(body), "required": True}
        if params:
            op["parameters"] = list(params)
        return op

    headers = [
        {"name": name, "in": "header", "schema": {"type": "string", **opts}}
        for name, opts in [
            ("Idempotency-Key", {"minLength": 1, "maxLength": 128}),
            ("X-Refresh-Mode", {"enum": ["auto", "local", "fresh"]}),
            ("X-Corpus-Snapshot", {"format": "uuid"}),
        ]
    ]
    identity = {
        "name": "id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "format": "uuid"},
    }
    paging = [
        {
            "name": name,
            "in": "query",
            "schema": {"type": "integer", "minimum": lo, "maximum": hi, "default": default},
        }
        for name, lo, hi, default in [("limit", 1, 50, 20), ("offset", 0, 2147483647, 0)]
    ]
    cursor = {"name": "cursor", "in": "query", "schema": {"type": "string"}}
    login = operation("login", "Token", body="Login")
    login["security"] = []
    rpc = operation("mcp", "RpcResponse", 415, body="RpcRequest")
    rpc["responses"]["202"] = {"description": "Notification accepted"}
    return {
        "openapi": "3.1.0",
        "info": {"title": "Job Search Engine", "version": "1.1"},
        "security": [{"jwt": []}],
        "components": {
            "schemas": schemas,
            "securitySchemes": {"jwt": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
        },
        "paths": {
            "/v1/auth/login": {"post": login},
            "/v1/me": {"get": operation("getProfile", "Profile")},
            "/v1/settings": {
                "get": operation("getSettings", "Settings"),
                "put": operation("replaceSettings", "Settings", body="Settings"),
            },
            "/v1/saved-searches": {
                "get": operation("listSavedSearches", "SavedSearches", 422, params=paging),
                "post": operation("saveSearch", "SavedSearch", body="SearchInput", status=201),
            },
            "/v1/saved-searches/{id}": {
                "get": operation("getSavedSearch", "SavedSearch", 404, 422, params=[identity]),
                "put": operation(
                    "replaceSavedSearch", "SavedSearch", 404, body="SearchInput", params=[identity]
                ),
                "delete": operation(
                    "deleteSavedSearch", None, 404, 422, status=204, params=[identity]
                ),
            },
            "/v1/saved-searches/{id}/run": {
                "post": operation(
                    "runSavedSearch",
                    "Accepted",
                    404,
                    409,
                    410,
                    413,
                    422,
                    status=202,
                    params=[identity, *headers],
                )
            },
            "/v1/search-runs": {
                "post": operation(
                    "startSearch",
                    "Accepted",
                    409,
                    410,
                    body="SearchRequest",
                    status=202,
                    params=headers,
                )
            },
            "/v1/search-runs/{id}": {
                "get": operation("getRun", "Run", 404, 410, 422, params=[identity])
            },
            "/v1/search-runs/{id}/results": {
                "get": operation(
                    "getResultPage", "ResultPage", 404, 409, 410, 422, params=[identity, cursor]
                )
            },
            "/v1/providers": {"get": operation("getProviders", "Providers")},
            "/mcp": {"post": rpc},
        },
    }


if __name__ == "__main__":
    print(json.dumps(spec(), ensure_ascii=False, indent=2))

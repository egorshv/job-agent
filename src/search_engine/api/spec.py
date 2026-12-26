"""Generate OpenAPI 3.1 from the approved JSON Schema files. No provider access."""

import json
from pathlib import Path
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker

from search_engine.ports import Query, Record, Status

ROOT = Path(__file__).resolve().parents[3] / "docs/job-search-engine/contracts"


def load(name):
    schema = json.loads((ROOT / f"{name}.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


REQUEST = load("search-request")
PAGE = load("result-page")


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
    ]:
        schema = json.loads(json.dumps(source).replace("#/$defs/", f"#/components/schemas/{name}_"))
        for key, definition in schema.pop("$defs", {}).items():
            schemas[f"{name}_{key}"] = definition
        schemas[name] = schema

    def content(name):
        return {"application/json": {"schema": {"$ref": "#/components/schemas/" + name}}}

    schemas["Providers"] = {"type": "array", "items": {"type": "object"}}
    schemas["Error"] = {
        "type": "object",
        "required": ["code", "path"],
        "properties": {"code": {"type": "string"}, "path": {"type": "string"}},
    }
    errors = {
        400: "Invalid JSON",
        401: "Authentication required",
        403: "Insufficient scope",
        404: "Resource unavailable",
        409: "Conflict or pending",
        410: "Gone",
        413: "Body too large",
        422: "Invalid input",
        429: "Budget exceeded",
        503: "Retry later",
    }

    def operation(name, description, *codes):
        code = "202" if name == "Accepted" else "200"
        responses = {code: {"description": description, "content": content(name)}}
        for error in (401, 403, 429, 503, *codes):
            responses[str(error)] = {"description": errors[error], "content": content("Error")}
        return {
            "operationId": "get" + name if code == "200" else "startSearch",
            "responses": responses,
        }

    start = operation("Accepted", "Queued or replayed", 400, 409, 410, 413, 422)
    start["responses"]["202"]["headers"] = {"Location": {"schema": {"type": "string"}}}
    start["requestBody"] = {"content": content("SearchRequest"), "required": True}
    start["parameters"] = [
        {"name": name, "in": "header", "schema": {"type": "string", **opts}}
        for name, opts in [
            ("Idempotency-Key", {"minLength": 1, "maxLength": 128}),
            ("X-Refresh-Mode", {"enum": ["auto", "local", "fresh"], "default": "auto"}),
            ("X-Corpus-Snapshot", {"format": "uuid"}),
        ]
    ]
    run = operation("Run", "Owner only", 404, 410, 422)
    result = operation("ResultPage", "Authorized recipient only", 404, 409, 410, 422)
    identity = {
        "name": "id",
        "in": "path",
        "required": True,
        "schema": {"type": "string", "format": "uuid"},
    }
    run["parameters"] = [identity]
    result["parameters"] = [
        identity,
        {"name": "cursor", "in": "query", "schema": {"type": "string"}},
    ]
    return {
        "openapi": "3.1.0",
        "info": {"title": "Job Search Engine", "version": "1.0"},
        "security": [{"service": []}],
        "components": {
            "schemas": schemas,
            "securitySchemes": {"service": {"type": "http", "scheme": "bearer"}},
        },
        "paths": {
            "/v1/search-runs": {"post": start},
            "/v1/search-runs/{id}": {"get": run},
            "/v1/search-runs/{id}/results": {"get": result},
            "/v1/providers": {"get": operation("Providers", "Operator only")},
        },
    }


if __name__ == "__main__":
    print(json.dumps(spec(), ensure_ascii=False, indent=2))

import json
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from search_engine.bootstrap import Problem
from search_engine.bootstrap.accounts import AccountService
from search_engine.ports import InvalidQuery, SnapshotGone
from search_engine.ports.accounts import Login, SearchInput, Settings

from . import mcp
from .spec import spec


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


async def _body(request, *, empty=False):
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > 65536:
            raise Problem(413, "BODY_LIMIT")
        body.extend(part)
    if empty:
        if body:
            raise Problem(422, "UNEXPECTED_BODY")
        return
    try:
        payload = json.loads(
            body.decode("utf8"),
            object_pairs_hook=_unique,
            parse_constant=lambda _: float("nan"),
        )
        json.dumps(payload, allow_nan=False, ensure_ascii=False).encode()
        return payload
    except (ValueError, RecursionError):
        raise Problem(400, "INVALID_JSON") from None


def _uuid(value):
    try:
        return UUID(value)
    except ValueError:
        raise Problem(422, "INVALID_ID", "id") from None


def _options(request):
    for header in ("X-Refresh-Mode", "X-Corpus-Snapshot", "Idempotency-Key"):
        if len(request.headers.getlist(header)) > 1:
            raise Problem(422, "DUPLICATE_HEADER", header)
    snapshot = request.headers.get("X-Corpus-Snapshot")
    return {
        "mode": request.headers.get("X-Refresh-Mode"),
        "snapshot_id": _uuid(snapshot) if snapshot is not None else None,
        "key": request.headers.get("Idempotency-Key"),
    }


def _accepted(result):
    return JSONResponse(
        result.model_dump(mode="json"),
        status_code=202,
        headers={"Location": f"/v1/search-runs/{result.search_run_id}"},
    )


def build(service):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.openapi = spec

    @app.middleware("http")
    async def disable_cache(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    def authenticate(request: Request):
        headers = request.headers.getlist("authorization")
        if len(headers) == 1 and service.credentials:
            account = service.credentials.verify(service.db, headers[0], service.clock())
            if account:
                return AccountService(service, account)
        raise Problem(401, "UNAUTHORIZED")

    Current = Annotated[AccountService, Depends(authenticate)]

    @app.exception_handler(Problem)
    async def failure(req, exc):
        return JSONResponse(
            {"code": exc.code, "path": exc.path},
            status_code=exc.status,
            headers={"WWW-Authenticate": "Bearer"} if exc.status == 401 else None,
        )

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    async def malformed(req, exc):
        return await failure(req, Problem(422, "INVALID_INPUT"))

    @app.exception_handler(InvalidQuery)
    async def invalid(req, exc):
        return await failure(req, Problem(422, exc.code, exc.path))

    @app.exception_handler(SnapshotGone)
    async def gone(req, exc):
        return await failure(req, Problem(410, "SNAPSHOT_GONE"))

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(req, exc):
        return await failure(req, Problem(503, "UNAVAILABLE"))

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/ready")
    def ready():
        with service.db.connect() as conn:
            conn.execute(text("select 1 from search_run, user_credential limit 0"))
        return {"status": "ready"}

    @app.post("/v1/auth/login")
    async def login(request: Request):
        data = Login.model_validate(await _body(request))
        if not service.credentials or "\x00" in data.username:
            raise Problem(401, "UNAUTHORIZED")
        return await run_in_threadpool(service.credentials.login, service.db, data, service.clock)

    @app.get("/v1/me")
    def profile(user: Current):
        return user.profile()

    @app.get("/v1/settings")
    def settings(user: Current):
        return user.settings

    @app.put("/v1/settings")
    async def replace_settings(request: Request, user: Current):
        data = Settings.model_validate(await _body(request))
        return await run_in_threadpool(user.update_settings, data)

    @app.get("/v1/saved-searches")
    def searches(
        user: Current,
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        offset: Annotated[int, Query(ge=0, le=2147483647)] = 0,
    ):
        return user.list_searches(limit, offset)

    @app.post("/v1/saved-searches", status_code=201)
    async def save(request: Request, user: Current):
        data = SearchInput.model_validate(await _body(request))
        return await run_in_threadpool(user.save_search, data)

    @app.get("/v1/saved-searches/{id}")
    def saved(id: str, user: Current):
        return user.get_search(_uuid(id))

    @app.put("/v1/saved-searches/{id}")
    async def replace(id: str, request: Request, user: Current):
        data = SearchInput.model_validate(await _body(request))
        return await run_in_threadpool(user.save_search, data, _uuid(id))

    @app.delete("/v1/saved-searches/{id}", status_code=204)
    def remove(id: str, user: Current):
        user.delete_search(_uuid(id))
        return Response(status_code=204)

    @app.post("/v1/saved-searches/{id}/run")
    async def run_saved(id: str, request: Request, user: Current):
        await _body(request, empty=True)
        return _accepted(await run_in_threadpool(user.run_saved, _uuid(id), **_options(request)))

    @app.post("/v1/search-runs")
    async def submit(request: Request, user: Current):
        options = _options(request)
        return _accepted(await run_in_threadpool(user.submit, await _body(request), **options))

    @app.get("/v1/search-runs/{id}")
    def details(id: str, user: Current):
        return user.details(_uuid(id))

    @app.get("/v1/search-runs/{id}/results")
    def results(id: str, user: Current, cursor: str | None = None):
        return user.results(_uuid(id), cursor)

    @app.get("/v1/providers")
    def providers(user: Current):
        return service.registry.describe()

    @app.post("/mcp")
    async def mcp_request(request: Request, user: Current):
        mcp.check_headers(request.headers)
        try:
            message = await _body(request)
        except Problem as exc:
            if exc.code == "INVALID_JSON":
                return mcp.error(None, -32700, "Parse error")
            raise
        return await run_in_threadpool(mcp.handle, user, message)

    return app

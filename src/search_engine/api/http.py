import json
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from search_engine.bootstrap import Problem
from search_engine.ports import InvalidQuery, SnapshotGone

from .spec import spec


def _unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _uuid(value):
    try:
        return UUID(value)
    except ValueError:
        raise Problem(422, "INVALID_ID", "id") from None


def build(service):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.openapi = spec

    @app.middleware("http")
    async def disable_cache(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    def authenticate(req, role):
        headers = req.headers.getlist("authorization")
        actor = service.credentials.verify(headers[0]) if len(headers) == 1 else None
        if not actor:
            raise Problem(401, "UNAUTHORIZED")
        if actor.role != role:
            raise Problem(403, "FORBIDDEN")
        return actor

    @app.exception_handler(Problem)
    async def failure(req, exc):
        return JSONResponse(
            {"code": exc.code, "path": exc.path},
            status_code=exc.status,
            headers={"WWW-Authenticate": "Bearer"} if exc.status == 401 else None,
        )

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
            conn.execute(text("select 1 from search_run limit 0"))
        return {"status": "ready"}

    @app.post("/v1/search-runs")
    async def submit(request: Request):
        actor = authenticate(request, "operator")
        for header in ("X-Refresh-Mode", "X-Corpus-Snapshot", "Idempotency-Key"):
            if len(request.headers.getlist(header)) > 1:
                raise Problem(422, "DUPLICATE_HEADER", header)
        mode = request.headers.get("X-Refresh-Mode", "auto")
        snapshot = request.headers.get("X-Corpus-Snapshot")
        key = request.headers.get("Idempotency-Key")
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 65536:
                raise Problem(413, "BODY_LIMIT")
            body.extend(part)
        try:
            payload = json.loads(
                body.decode("utf8"),
                object_pairs_hook=_unique,
                parse_constant=lambda _: float("nan"),
            )
            json.dumps(payload, allow_nan=False)
        except (ValueError, RecursionError):
            raise Problem(400, "INVALID_JSON") from None
        result = await run_in_threadpool(
            service.submit,
            actor.owner,
            payload,
            mode,
            _uuid(snapshot) if snapshot is not None else None,
            key,
        )
        return JSONResponse(
            result.model_dump(mode="json"),
            status_code=202,
            headers={"Location": f"/v1/search-runs/{result.search_run_id}"},
        )

    @app.get("/v1/search-runs/{id}")
    def details(request: Request, id: str):
        actor = authenticate(request, "operator")
        return service.get(actor.owner, _uuid(id))

    @app.get("/v1/search-runs/{id}/results")
    def results(request: Request, id: str, cursor: str | None = None):
        actor = authenticate(request, "downstream")
        return service.results(actor, _uuid(id), cursor)

    @app.get("/v1/providers")
    def providers(request: Request):
        authenticate(request, "operator")
        return service.registry.describe()

    return app

"""Local operator UI. This app is intentionally separate from the v1 recipient API."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from search_engine.bootstrap import Problem
from search_engine.domain.freshness import WEEKLY_DIGEST, observation_status
from search_engine.domain.title import match_title
from search_engine.ports import InvalidQuery, SnapshotGone
from search_engine.providers.local_jobs import valid_listing
from search_engine.stand.runtime import CASES, ROUTES, SOURCES, start
from search_engine.stand.sources import LIVE, describe, readiness, service_key
from search_engine.storage import tables as t

type Mode = Literal["demo", "live"]
type Term = Annotated[str, Field(min_length=1, max_length=100)]
type Source = Literal["P12", "P02", "P03", "P13", "P14", "TG"]


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    market: Literal["RU", "INTERNATIONAL"]
    title_keywords: list[Term] = Field(min_length=1, max_length=12)
    exclude_keywords: list[Term] = Field(default_factory=list, max_length=12)
    sources: list[Source] = Field(min_length=1, max_length=4)
    public_read: bool = False
    private_read: bool = False


def view(service, mode, run_id, source="P12"):
    run = service.get(mode, run_id)
    data = {"mode": mode, "id": str(run_id), "status": run.status, "warnings": run.warnings}
    if mode == "live":
        data["source"] = source
        if source == "P13":
            data["channel"] = service.ingestion.permits.route.channel
    if not run.report:
        return data
    report = run.report
    data.update(
        request=run.request,
        stats={
            key: report[key]
            for key in (
                "snapshot",
                "MATCH",
                "duplicates",
                "unique",
                "reasons",
                "attempts",
                "received",
                "invalid",
                "duration_seconds",
                "as_of",
            )
        },
        providers={p: state for p, state in report["outcomes"].items() if state != "skipped"},
    )
    if data.get("channel") == "EMAIL":
        data["stats"]["window_days"] = WEEKLY_DIGEST.days
    if run.status not in ("COMPLETED", "PARTIAL"):
        return data
    if mode == "live" and report["received"] and report["received"] == report["invalid"]:
        return {**data, "status": "FAILED", "warnings": ["SCHEMA_ERROR", *run.warnings]}
    at = service.clock()
    snapshot = service.store.read(mode, run.snapshot_id, at, service.policy)
    unavailable = service.store.unavailable(mode, run.snapshot_id, at)
    rows = {r.observation_id: r for r in snapshot.observations}
    result = service.search.evaluate(run.normalized, snapshot)
    matches = {e.observation_id: e.matched_keywords for e in result.evidence}

    def card(row, refs, matched, conflict=False):
        if any(
            r.observation_id in unavailable or observation_status(r, at) != "FRESH" for r in refs
        ):
            raise SnapshotGone
        item = {
            "job_id": str(row.job_id),
            "title": row.job_title,
            "company": row.company_name,
            "sources": sorted({r.route.provider_id for r in refs}),
            "matched": matched,
            "conflict": conflict,
            "titles": [r.job_title for r in refs],
        }
        if mode == "live":
            if (
                any(r.route.provider_id != source for r in refs)
                or row.job_status != ("UNKNOWN" if source != "P12" else "OPEN")
                or not row.link_permitted
                or not valid_listing(source, row.application_url, row.attribution_url)
            ):
                raise SnapshotGone
            item.update(
                url=row.application_url,
                status="LISTED" if source != "P12" else row.job_status,
                attribution=row.attribution_url,
                checked_at=row.published_at if source == "TG" else row.collected_at,
                valid_until=row.valid_until.astimezone(UTC),
            )
            if source == "P13":
                item.update(
                    work_format=row.work_format,
                    relocation_required=row.relocation_required,
                    job_location=row.job_location,
                )
        return item

    items = [
        card(
            rows[group.representative],
            [rows[ref] for ref in group.references],
            matches[group.representative],
            group.title_conflict,
        )
        for group in result.results
    ]
    if len(items) != report["unique"]:
        raise SnapshotGone
    if mode == "live" and LIVE[source].selectable_market:
        # The market gate runs before title filtering. Only show matching posts
        # separately, without assigning a country or changing the search report.
        unknown = []
        for evidence in result.evidence:
            if evidence.reason != "MARKET_UNKNOWN":
                continue
            row = rows[evidence.observation_id]
            title = match_title(run.normalized, row.job_title)
            if title.reason == "MATCH":
                unknown.append(card(row, [row], title.included))
        data["unknown_market_items"] = sorted(unknown, key=lambda i: i["checked_at"], reverse=True)
    # Unrelated cached rows must not mask a failed refresh.
    if (
        mode == "live"
        and not items
        and not data.get("unknown_market_items")
        and any(i["status"] == "FAILED" for i in report["ingests"])
    ):
        return {**data, "status": "FAILED"}
    if mode == "live" and source != "P12":
        # The evidence time is the source timestamp, potentially hours before
        # the request. Only count matching versions actually written by this run.
        ids = [UUID(record["ingest_id"]) for record in report["ingests"]]
        obs = t.observation.c
        with service.db.connect() as conn:
            data["stats"]["verified_now"] = conn.scalar(
                sa.select(sa.func.count())
                .select_from(t.observation)
                .where(
                    obs.owner == mode,
                    obs.ingest_id.in_(ids),
                    obs.observation_id.in_([g.representative for g in result.results]),
                )
            )
    elif mode == "live":
        data["stats"]["verified_now"] = sum(
            item["checked_at"] >= datetime.fromisoformat(run.started_at) for item in items
        )
    return {**data, "items": items}


def error(code, status):
    return JSONResponse({"code": code}, status_code=status, headers={"Cache-Control": "no-store"})


def create_app(runtime=start):
    @asynccontextmanager
    async def lifespan(app):
        with runtime() as (services, workers):
            app.state.services, app.state.workers = services, workers
            yield

    app = FastAPI(lifespan=lifespan, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Block cross-origin reads and writes, including simple form POSTs.
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if request.headers.get("x-search-stand") != "1" or (
                origin is not None and origin != f"http://{request.headers.get('host')}"
            ):
                return error("LOCAL_ONLY", 403)
            if request.method == "POST":
                size = request.headers.get("content-length", "")
                if not size.isdecimal() or len(size) > 5 or int(size) > 16384:
                    return error("INVALID_STRUCTURE", 413)
                if request.headers.get("content-type", "").split(";")[0] != "application/json":
                    return error("INVALID_STRUCTURE", 415)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return error("INVALID_STRUCTURE", 422)

    @app.exception_handler(Problem)
    async def problem(request, exc):
        return error(exc.code, exc.status)

    @app.exception_handler(InvalidQuery)
    async def invalid_term(request, exc):
        return error(exc.code, 422)

    @app.exception_handler(SnapshotGone)
    async def expired(request, exc):
        return error("SNAPSHOT_GONE", 410)

    @app.get("/health")
    def health():
        for thread in app.state.workers:
            if not thread.is_alive():
                return error("WORKER_OFFLINE", 503)
        for service in app.state.services.values():
            with service.db.connect() as conn:
                conn.execute(sa.text("SELECT 1"))
        return {"status": "ok"}

    @app.get("/api/settings")
    def settings():
        return {
            "sources": SOURCES,
            "live": describe(app.state.services),
            "cases": {r["id"]: r["request"] for r in CASES["runs"]},
        }

    @app.post("/api/{mode}/runs", status_code=202)
    def submit(mode: Mode, body: Search):
        source = body.sources[0]
        if mode == "live":
            if (
                body.public_read != (source == "P12")
                or body.private_read != (source != "P12")
                or len(body.sources) != 1
                or source not in LIVE
                or (not LIVE[source].selectable_market and body.market != LIVE[source].market)
            ):
                raise Problem(422, "PUBLIC_SCOPE")
            if len(body.title_keywords) > 3:
                raise Problem(422, "TOO_MANY_TERMS")
            if issue := readiness(app.state.services, source):
                raise Problem(409, issue)
        elif body.public_read or body.private_read or not set(body.sources) <= ROUTES.keys():
            raise Problem(422, "PUBLIC_SCOPE")
        service = app.state.services[service_key(source) if mode == "live" else mode]
        payload = body.model_dump(exclude={"sources", "public_read", "private_read"})
        service.search.normalize(payload)
        snapshot_id = None
        if mode == "demo":
            routes = tuple(ROUTES[p] for p in dict.fromkeys(body.sources))
            snapshot_id = service.store.capture(
                mode, routes, service.clock(), service.policy
            ).snapshot_id
        accepted = service.submit(mode, payload, snapshot_id=snapshot_id)
        path = f"{mode}/runs/{accepted.search_run_id}"
        if mode == "live":
            path += f"?source={source}"
        return {"id": accepted.search_run_id, "status": accepted.status, "path": path}

    @app.get("/api/{mode}/runs/{run_id}")
    def result(mode: Mode, run_id: UUID, source: Source | None = None):
        if mode == "demo":
            if source is not None:
                raise Problem(422, "PUBLIC_SCOPE")
            return view(app.state.services[mode], mode, run_id)
        source = source or "P12"  # Backwards-compatible with the initial stand.
        if source not in LIVE:
            raise Problem(422, "PUBLIC_SCOPE")
        if issue := readiness(app.state.services, source):
            raise Problem(409, issue)
        return view(app.state.services[service_key(source)], mode, run_id, source)

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


app = create_app()

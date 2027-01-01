"""Local operator UI. This app is intentionally separate from the v1 recipient API."""

from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from search_engine.bootstrap import Problem
from search_engine.domain.freshness import WEEKLY_DIGEST, observation_status
from search_engine.domain.title import match_title, normalize_terms
from search_engine.ports import InvalidQuery, MarketFilter, PublicationHours, SnapshotGone
from search_engine.providers.catalog import CAREER_BOARDS
from search_engine.providers.local_jobs import valid_listing
from search_engine.search.matching import listing_date
from search_engine.stand.runtime import CASES, ROUTES, SOURCES, start
from search_engine.stand.sources import (
    LIVE,
    MAX_HIRIFY_TERMS,
    MAX_LIVE_TERMS,
    describe,
    readiness,
    service_key,
)
from search_engine.storage import tables as t

type Mode = Literal["demo", "live"]
type Term = Annotated[str, Field(min_length=1, max_length=100)]
type Source = Literal["P12", "P02", "P03", "P04", "P13", "P14", "TG", "ROK", "P16", "P17", "P18"]


class Search(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    market: MarketFilter
    published_within_hours: PublicationHours | None = None
    title_keywords: list[Term] = Field(min_length=1, max_length=12)
    exclude_keywords: list[Term] = Field(default_factory=list, max_length=12)
    sources: list[Source] = Field(min_length=1, max_length=len(LIVE))
    public_read: bool = False
    private_read: bool = False


def view(service, mode, run, source=None):
    data = {
        "mode": mode,
        "id": str(run.search_run_id),
        "status": run.status,
        "warnings": run.warnings,
    }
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
    if run.normalized.published_within_hours:
        data["stats"]["reasons"] = {"DATE_UNKNOWN": 0, "OUTSIDE_PERIOD": 0, **report["reasons"]}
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
        date_kind, date = listing_date(row)
        item = {
            "job_id": str(row.job_id),
            "title": row.job_title,
            "company": row.company_name,
            "markets": row.job_market,
            "date_kind": date_kind,
            "date": date,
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
            if source == "P12":
                item["location_requirements"] = row.location_requirements
            elif source == "P02":
                item["work_format"] = row.work_format
            elif source in ("P13", "ROK") or source in CAREER_BOARDS:
                item.update(work_format=row.work_format, job_location=row.job_location)
                if source == "P13":
                    item["relocation_required"] = row.relocation_required
                elif source == "ROK":
                    # A re-read can return the same timestamp in the database time zone.
                    item["checked_at"] = row.collected_at.astimezone(UTC)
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
    if mode == "live" and source == "P12":
        restricted = []
        for evidence in result.evidence:
            if evidence.reason == "LOCATION_RESTRICTED":
                row = rows[evidence.observation_id]
                restricted.append(card(row, [row], evidence.matched_keywords))
        data["location_restricted_items"] = sorted(restricted, key=by_date, reverse=True)
    if mode == "live" and LIVE[source].selectable_market and run.normalized.market != "ALL":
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
        and not data.get("location_restricted_items")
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
    return {**data, "items": sorted(items, key=by_date, reverse=True)}


def by_date(item):
    return item["date"] or datetime.min.replace(tzinfo=UTC)


def combined_view(services, run_id, sources):
    """Poll independent queues under one ID. Never cache authorized cards between polls."""
    runs, parts = {}, {}
    for pid in sources:
        if issue := readiness(services, pid):
            parts[pid] = {"status": "FAILED", "warnings": [issue]}
            continue
        service = services[service_key(pid)]
        try:
            runs[pid] = service.get("live", run_id)
        except SnapshotGone:
            parts[pid] = {"status": "FAILED", "warnings": ["SNAPSHOT_GONE"]}

    data = {"id": str(run_id), "mode": "live", "sources": sources}
    if any(not run.finished_at for run in runs.values()):
        return {**data, "status": "WAITING", "warnings": []}
    for pid, run in runs.items():
        try:
            parts[pid] = view(services[service_key(pid)], "live", run, pid)
        except SnapshotGone:
            parts[pid] = {"status": "FAILED", "warnings": ["SNAPSHOT_GONE"]}

    data["details"] = {
        pid: {"warnings": part["warnings"], "status": part["status"], "stats": part.get("stats")}
        for pid, part in parts.items()
    }
    data["warnings"] = sorted({w for part in parts.values() for w in part["warnings"]})
    usable = [p for p in parts.values() if "items" in p]
    if not usable:
        return {**data, "status": "FAILED"}

    # A failed read can still have matches in its old snapshot. Only count visible
    # results, but include every source's load attempts and validation errors.
    stats = [p["stats"] for p in usable]
    loads = [p["stats"] for p in parts.values() if "stats" in p]
    totals = {
        key: sum(s[key] for s in stats)
        for key in ("snapshot", "MATCH", "duplicates", "unique", "verified_now")
    }
    for key in ("attempts", "received", "invalid"):
        totals[key] = sum(s[key] for s in loads)
    reasons = Counter()
    for part in stats:
        reasons.update(part["reasons"])
    totals["reasons"] = dict(reasons)
    totals["duration_seconds"] = max(s["duration_seconds"] for s in loads)

    def merge_cards(key):
        return sorted(
            (item for part in usable for item in part.get(key, [])), key=by_date, reverse=True
        )

    data.update(
        request=usable[0]["request"],
        status="COMPLETED"
        if all(p["status"] == "COMPLETED" for p in parts.values())
        else "PARTIAL",
        stats=totals,
        providers={
            pid: p["providers"][pid] if "items" in p else "failed" for pid, p in parts.items()
        },
        items=merge_cards("items"),
        unknown_market_items=merge_cards("unknown_market_items"),
        location_restricted_items=merge_cards("location_restricted_items"),
    )
    return data


def error(code, status):
    return JSONResponse({"code": code}, status_code=status, headers={"Cache-Control": "no-store"})


def _check_channel(request: Request, sources, services):
    """Bind the MCP permission to the channel of the actual running service."""
    marker = request.headers["x-search-stand"]
    if marker == "1":
        return
    service = services.get(service_key("P13"))
    if (
        "P13" not in sources
        or service is None
        or marker != f"mcp-p13-{service.ingestion.permits.route.channel}"
    ):
        raise Problem(403, "LOCAL_ONLY")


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
            markers = request.headers.getlist("x-search-stand")
            if markers != ["1"] and not (
                request.url.path.startswith("/api/live/runs")
                and markers in (["mcp-p13-HTML"], ["mcp-p13-EMAIL"])
            ):
                return error("LOCAL_ONLY", 403)
            if origin is not None and origin != f"http://{request.headers.get('host')}":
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
    def submit(request: Request, mode: Mode, body: Search):
        selected = set(body.sources)
        services = app.state.services
        _check_channel(request, selected, services)
        if len(selected) != len(body.sources):
            raise Problem(422, "INVALID_STRUCTURE")
        if mode == "live":
            if (
                body.public_read != ("P12" in selected)
                or body.private_read != bool(selected - {"P12"})
                or not selected <= LIVE.keys()
                or any(
                    not LIVE[pid].selectable_market and body.market not in ("ALL", LIVE[pid].market)
                    for pid in selected
                )
            ):
                raise Problem(422, "PUBLIC_SCOPE")
            if "P02" in selected and len(body.title_keywords) > MAX_HIRIFY_TERMS:
                raise Problem(422, "HIRIFY_TOO_MANY_TERMS")
            if len(body.title_keywords) > MAX_LIVE_TERMS:
                raise Problem(422, "TOO_MANY_TERMS")
            # All access checks precede the first enqueue, including mixed public/private runs.
            for pid in body.sources:
                if issue := readiness(services, pid):
                    raise Problem(409, issue)
        elif body.public_read or body.private_read or not selected <= ROUTES.keys():
            raise Problem(422, "PUBLIC_SCOPE")
        payload = body.model_dump(
            exclude={"sources", "public_read", "private_read"}, exclude_none=True
        )
        query = normalize_terms(payload)
        run_id = uuid4()
        path = f"{mode}/runs/{run_id}"
        if mode == "demo":
            service = services[mode]
            routes = tuple(ROUTES[p] for p in body.sources)
            snapshot_id = service.store.capture(
                mode, routes, service.clock(), service.policy
            ).snapshot_id
            service.submit_normalized(mode, payload, query, snapshot_id=snapshot_id, run_id=run_id)
        else:
            for pid in body.sources:
                services[service_key(pid)].submit_normalized(mode, payload, query, run_id=run_id)
            path += "?" + urlencode({"source": body.sources}, doseq=True)
        return {"id": run_id, "status": "QUEUED", "path": path}

    @app.get("/api/{mode}/runs/{run_id}")
    def result(
        request: Request,
        mode: Mode,
        run_id: UUID,
        source: Annotated[list[Source] | None, Query()] = None,
    ):
        services = app.state.services
        if mode == "demo":
            if source is not None:
                raise Problem(422, "PUBLIC_SCOPE")
            return view(services[mode], mode, services[mode].get(mode, run_id))
        sources = source or ["P12"]  # Backwards-compatible with the initial stand.
        _check_channel(request, sources, services)
        if len(set(sources)) != len(sources) or not set(sources) <= LIVE.keys():
            raise Problem(422, "PUBLIC_SCOPE")
        if len(sources) > 1:
            return combined_view(services, run_id, sources)
        pid = sources[0]
        if issue := readiness(services, pid):
            raise Problem(409, issue)
        service = services[service_key(pid)]
        return view(service, mode, service.get(mode, run_id), pid)

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True))
    return app


app = create_app()

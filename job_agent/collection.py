"""Shared scheduler and HTTP entry points for owner-only collection."""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from backend.accounts.auth import require_owner
from backend.accounts.context import current_account, use_account
from backend.accounts.owned import get_owned_or_404
from backend.models.db import Account, JobRun, SessionLocal, get_db, utcnow
from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from . import providers
from .imports import store_items
from .models import SearchProfile, SourceState
from .profile import current_profile

router = APIRouter(dependencies=[Depends(require_owner)])
RUN_TYPE = "agent_collection"
LEASE = timedelta(minutes=15)
logger = logging.getLogger(__name__)


def lock_owner(db):
    return (
        db.query(Account).filter_by(id=current_account.get(), role="owner").with_for_update().one()
    )


def claim(settings, now, key=None, manual=False):
    with SessionLocal() as db, db.begin():
        lock_owner(db)
        if key:
            existing = (
                db.query(JobRun)
                .filter(JobRun.job_type == RUN_TYPE, JobRun.meta["key"].as_string() == key)
                .first()
            )
            if existing:
                return existing.id, False
        version, criteria = current_profile(db)
        due = []
        for source in providers.available(criteria):
            state = db.query(SourceState).filter_by(source=source).first()
            if state:
                if state.status == "RUNNING" and now - state.last_attempt < LEASE:
                    continue
                if (
                    not manual
                    and state.status not in ("RUNNING", "PROFILE_CHANGED")
                    and now - state.last_attempt < timedelta(minutes=settings.interval_minutes)
                ):
                    continue
            due.append(source)
        if not due:
            return None, False
        if version == 0:
            version = 1
            db.add(SearchProfile(version=version, criteria=criteria.model_dump()))
        run = JobRun(
            job_type=RUN_TYPE,
            trigger="manual" if manual else "scheduler",
            status="running",
            started_at=now,
            meta={
                "key": key,
                "profile_version": version,
                "sources": {s: {"status": "RUNNING"} for s in due},
            },
        )
        db.add(run)
        db.flush()
        for source in due:
            state = db.query(SourceState).filter_by(source=source).first()
            if state is None:
                state = SourceState(source=source)
                db.add(state)
            elif state.status == "RUNNING":
                stale = db.query(JobRun).filter_by(id=state.run_id, status="running").first()
                if stale:
                    stale.status = "failed"
                    stale.error = "INTERRUPTED"
                    stale.finished_at = now
            state.run_id = run.id
            state.status = "RUNNING"
            state.last_attempt = now
        return run.id, True


def finish_source(run_id, source, version, page, status):
    with SessionLocal() as db, db.begin():
        lock_owner(db)
        state = (
            db.query(SourceState).filter_by(source=source, run_id=run_id, status="RUNNING").first()
        )
        if not state:
            return
        run = get_owned_or_404(db, JobRun, run_id)
        stats = {"items_seen": 0, "inserted": 0, "updated": 0, "unchanged": 0, "errors": 1}
        if current_profile(db)[0] != version:
            status = "PROFILE_CHANGED"
        elif page is not None:
            meta = store_items(db, source, page.items, version)
            stats = {key: meta[key] for key in ("items_seen", "inserted", "updated", "unchanged")}
            stats["errors"] = page.errors
            state.cursor = page.cursor
            if not page.errors or page.items:
                state.last_success = utcnow()
            run.meta = {
                **run.meta,
                "observations": {**run.meta.get("observations", {}), source: meta["observations"]},
            }
        state.stats = stats
        state.status = status
        results = {**run.meta["sources"], source: {"status": status, **stats}}
        run.meta = {**run.meta, "sources": results}
        if not any(row["status"] == "RUNNING" for row in results.values()):
            run.status = (
                "completed" if all(row["status"] == "OK" for row in results.values()) else "partial"
            )
            run.finished_at = utcnow()


def execute(run_id, account_id, settings):
    with use_account(account_id), SessionLocal() as db:
        run = get_owned_or_404(db, JobRun, run_id)
        version = run.meta["profile_version"]
        criteria = current_profile(db)[1]
        tasks = {
            s.source: s.cursor
            for s in db.query(SourceState).filter_by(run_id=run_id, status="RUNNING")
        }
        now = run.started_at

    def collect(source):
        with use_account(account_id):
            try:
                with SessionLocal() as session:
                    if current_profile(session)[0] != version:
                        raise providers.SourceError("PROFILE_CHANGED")
                page = providers.fetch(source, settings, criteria, tasks[source], now)
                finish_source(
                    run_id, source, version, page, "PARSER_CHANGED" if page.errors else "OK"
                )
            except providers.SourceError as exc:
                finish_source(run_id, source, version, None, str(exc))
            except Exception as exc:
                # Avoid logging bodies, credentials and SQL parameter values.
                logger.error("Collection failed for %s (%s)", source, type(exc).__name__)
                finish_source(run_id, source, version, None, "IMPORT_ERROR")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(collect, tasks))


def scheduled_collection(settings):
    run_id, start = claim(settings, utcnow())
    if start:
        execute(run_id, current_account.get(), settings)


def health(db, criteria, settings):
    enabled = list(providers.available(criteria))
    states = {row.source: row for row in db.query(SourceState)}
    result = {}
    for source in dict.fromkeys([*enabled, *states]):
        state = states.get(source)
        status = state.status if state else "PENDING"
        if source not in enabled:
            status = "DISABLED"
        elif (source.endswith("_notifications") and not settings.can_read) or (
            source.startswith("rss:") and source[4:] not in settings.feeds
        ):
            status = "NOT_CONFIGURED"
        result[source] = {
            "status": status,
            "last_success": state.last_success.isoformat()
            if state and state.last_success
            else None,
            "last_attempt": state.last_attempt.isoformat() if state else None,
            "stats": state.stats if state else {},
        }
    return result


@router.get("/sources")
def sources(request: Request, db: Session = Depends(get_db)):
    return health(db, current_profile(db)[1], request.app.state.connections)


@router.post("/runs", status_code=202)
def run(
    request: Request,
    background: BackgroundTasks,
    idempotency_key: str | None = Header(None, min_length=1, max_length=128),
):
    if request.app.state.runtime.mode == "demo":
        raise HTTPException(409, "Demo mode does not contact providers")
    settings = request.app.state.connections
    key = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    run_id, start = claim(settings, utcnow(), key=key, manual=True)
    if not run_id:
        raise HTTPException(409, "No enabled sources available, or collection already running")
    if start:
        background.add_task(execute, run_id, current_account.get(), settings)
    return {"id": run_id}

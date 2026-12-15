"""Restricted entry point for the JobNavigator extension, with an owner-only daily digest."""

from contextlib import asynccontextmanager

from backend.accounts.context import current_account
from backend.accounts.settings import get_install_setting
from backend.main import api_key_auth
from backend.models.db import get_db
from backend.scheduler import scheduler, scheduler_disabled
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from . import collection, digest, imports, profile, resumes, scheduling
from .config import Connections, Runtime
from .migrations import REVISION, migrate


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.runtime = Runtime.load()
    app.state.connections = (
        Connections.load() if app.state.runtime.mode == "dry_run" else Connections()
    )
    migrate()
    enabled = app.state.runtime.mode == "dry_run" and not scheduler_disabled()
    if enabled:
        scheduling.start(app.state.connections)
    try:
        yield
    finally:
        if enabled:
            scheduler.shutdown(wait=False)


app = FastAPI(title="Job Agent", version="0.2.0", lifespan=lifespan)


@app.middleware("http")
async def authenticate(request: Request, call_next):
    response = await api_key_auth(request, call_next)
    response.headers["Cache-Control"] = "no-store"
    return response


def require_install_key(
    key: str | None = Security(APIKeyHeader(name="X-API-Key", auto_error=False)),
    db: Session = Depends(get_db),
):
    # Upstream supports a blank-key first run. This API always requires a keyed account.
    if not key or not current_account.get() or not get_install_setting(db, "dashboard_api_key"):
        raise HTTPException(401, "Authenticated account required")


@app.get("/health")
def health(request: Request):
    return {
        "status": "ok",
        "schema": REVISION,
        "mode": request.app.state.runtime.mode,
        "submission_enabled": False,
        "scheduler_running": scheduler.running,
    }


router = APIRouter(prefix="/api/agent", dependencies=[Depends(require_install_key)])
router.include_router(profile.router)
router.include_router(imports.router)
router.include_router(collection.router)
router.include_router(digest.router)
router.include_router(resumes.router)
app.include_router(router)

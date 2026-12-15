"""Atomic, owner-triggered import of a saved page into JobNavigator's job feed."""

import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from typing import Literal
from uuid import UUID

from backend.accounts.auth import require_owner
from backend.accounts.context import current_account
from backend.accounts.owned import get_owned_or_404
from backend.models.db import Account, Job, JobRun, get_db, utcnow
from backend.scraper._shared.dedup import make_external_id
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .config import Market
from .filtering import evaluate
from .models import Listing, SearchProfile
from .profile import current_profile
from .sources import MARKETS, MAX_BYTES, Item, SourceId, parse_page

router = APIRouter()
RUN_TYPE = "agent_import"


class ImportResult(BaseModel):
    id: UUID
    source: str
    profile_version: int
    items_seen: int
    inserted: int
    updated: int
    unchanged: int
    finished_at: datetime


def result(run):
    return ImportResult(id=run.id, finished_at=run.finished_at, **run.meta)


def persist_item(db: Session, source: str, item: Item):
    digest = hashlib.sha256(json.dumps(asdict(item), sort_keys=True).encode()).hexdigest()
    listing = db.query(Listing).filter_by(source=source, external_id=item.external_id).one_or_none()
    if listing:
        listing.last_seen = utcnow()
        if listing.content_hash == digest:
            return listing, "unchanged"
        listing.version += 1
        listing.content_hash = digest
        listing.attributes = item.attributes
        job = get_owned_or_404(db, Job, listing.job_id)
        # An existing upstream job can have richer data. Never replace it with an alert.
        if job.source == source:
            job.title = item.title
            job.company = item.company or job.company
            job.description = item.description or None
            job.cv_scores = {}
            job.best_cv = job.best_cv_score = job.scoring_report = job.cv_score_names = None
        return listing, "updated"

    key = make_external_id(item.company, item.title, item.url)
    job = db.query(Job).filter_by(external_id=key).one_or_none()
    if not job:
        job = Job(
            external_id=key,
            title=item.title,
            company=item.company or None,
            description=item.description or None,
            url=item.url,
            source=source,
            status="new",
        )
        db.add(job)
        db.flush()
    listing = Listing(
        job_id=job.id,
        source=source,
        market=MARKETS.get(source, "international"),
        attributes=item.attributes,
        url=item.url,
        external_id=item.external_id,
        content_hash=digest,
    )
    db.add(listing)
    db.flush()
    return listing, "inserted"


def store_items(db, source, items, version):
    counts = {"inserted": 0, "updated": 0, "unchanged": 0}
    observations = []
    for item in items:
        listing, change = persist_item(db, source, item)
        counts[change] += 1
        observations.append(
            {
                "listing_id": str(listing.id),
                "version": listing.version,
                "hash": listing.content_hash,
                "change": change,
            }
        )
    return {
        "profile_version": version,
        "source": source,
        "items_seen": len(items),
        "observations": observations,
        **counts,
    }


@router.post("/imports/{source}", status_code=201, dependencies=[Depends(require_owner)])
def import_page(source: SourceId, file: UploadFile, db: Session = Depends(get_db)) -> ImportResult:
    """Supply one saved EML or Himalayas API response. No network calls or job applications."""
    started = utcnow()
    raw = file.file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise HTTPException(413, "Import exceeds 2 MiB")
    try:
        items = parse_page(source, raw)
    except ValueError:
        raise HTTPException(422, "PARSER_CHANGED") from None

    # One short transaction per page. Profile edits and overlapping imports use the same lock.
    db.query(Account).filter_by(id=current_account.get()).with_for_update().one()
    version, criteria = current_profile(db)
    if not getattr(criteria.sources, source).enabled or MARKETS[source] not in criteria.markets:
        raise HTTPException(409, "SOURCE_DISABLED")
    if version == 0:
        version = 1
        db.add(SearchProfile(version=version, criteria=criteria.model_dump()))
    meta = store_items(db, source, items, version)
    run = JobRun(
        job_type=RUN_TYPE,
        trigger="manual",
        status="completed",
        started_at=started,
        finished_at=utcnow(),
        meta=meta,
    )
    db.add(run)
    db.commit()
    return result(run)


class RunStatus(BaseModel):
    id: UUID
    status: str
    started_at: datetime
    finished_at: datetime | None
    sources: dict


@router.get("/runs/{run_id}")
def get_run(run_id: UUID, db: Session = Depends(get_db)) -> ImportResult | RunStatus:
    run = get_owned_or_404(db, JobRun, run_id)
    if run.job_type == "agent_collection":
        return RunStatus(
            id=run.id,
            status=run.status,
            started_at=run.started_at,
            finished_at=run.finished_at,
            sources=run.meta.get("sources", {}),
        )
    if run.job_type != RUN_TYPE:
        raise HTTPException(404, "Import not found")
    return result(run)


Decision = Literal["MATCH", "REVIEW", "SKIP"]


class JobSummary(BaseModel):
    id: UUID
    title: str
    company: str | None
    source: str
    external_id: str
    url: str
    market: Market
    version: int
    first_seen: datetime
    last_seen: datetime
    decision: Decision
    reasons: list[str]
    attributes: dict
    allowed_to_submit: bool = False


class JobDetail(JobSummary):
    description: str | None


def jobs(db):
    return db.query(Job, Listing).join(Listing, Listing.job_id == Job.id)


def classify(job, listing, criteria):
    decision, reasons = evaluate(
        criteria, job.title or "", job.company, job.description, listing.attributes
    )
    if listing.market not in criteria.markets:
        decision, reasons = "SKIP", ["MARKET_DISABLED"]
    return JobSummary(
        id=job.id,
        title=job.title or "",
        company=job.company,
        source=listing.source,
        external_id=listing.external_id,
        url=listing.url,
        market=listing.market,
        version=listing.version,
        first_seen=listing.first_seen,
        last_seen=listing.last_seen,
        decision=decision,
        reasons=reasons,
        attributes=listing.attributes,
    )


@router.get("/jobs")
def list_jobs(
    market: Market | None = None,
    source: str | None = None,
    decision: Decision | None = None,
    since: datetime | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> list[JobSummary]:
    from itertools import islice

    rows = jobs(db)
    if market:
        rows = rows.filter(Listing.market == market)
    if source:
        rows = rows.filter(Listing.source == source)
    if since:
        rows = rows.filter(Listing.first_seen >= since)
    _, criteria = current_profile(db)
    rows = rows.order_by(Listing.first_seen.desc(), Listing.id)
    if not decision:
        return [
            classify(job, listing, criteria) for job, listing in rows.offset(offset).limit(limit)
        ]
    selected = (classify(job, listing, criteria) for job, listing in rows.yield_per(100))
    return list(islice((r for r in selected if r.decision == decision), offset, offset + limit))


@router.get("/jobs/{job_id}")
def get_job(job_id: UUID, db: Session = Depends(get_db)) -> JobDetail:
    row = jobs(db).filter(Job.id == job_id).order_by(Listing.first_seen).first()
    if row is None:
        raise HTTPException(404, "Job not found")
    job, listing = row
    return JobDetail(
        **classify(job, listing, current_profile(db)[1]).model_dump(), description=job.description
    )

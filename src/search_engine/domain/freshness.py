"""ADR-0004. Explicit, exclusive deadlines for search and downstream delivery."""

from datetime import datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, Field

from search_engine.ports import Observation, Record

FOUR_HOUR_FEED = timedelta(hours=8)
SIX_HOUR_XML = timedelta(hours=12)
DAILY_DIGEST = timedelta(hours=48)
WEEKLY_DIGEST = timedelta(days=7)


class FreshnessInput(Record):
    observed_at: AwareDatetime | None
    max_age: timedelta | None = Field(default=None, gt=timedelta())
    job_status: Literal["OPEN", "UNKNOWN", "CLOSED"]
    retain_until: AwareDatetime
    policy_until: AwareDatetime | None
    expires_at: AwareDatetime | None = None
    require_open: bool = False
    status_checked_at: AwareDatetime | None = None
    status_max_age: timedelta | None = Field(default=None, gt=timedelta())


class Freshness(Record):
    status: Literal["FRESH", "CLOSED", "STALE", "FRESHNESS_UNKNOWN"]
    valid_until: AwareDatetime | None = None


def calculate_freshness(data: FreshnessInput, at: datetime) -> Freshness:
    """Adapters supply time of the real observation, never replay/cache time."""
    if at.utcoffset() is None:
        raise ValueError("Expected a zone-aware clock")
    if data.job_status == "CLOSED" or (data.expires_at and data.expires_at <= at):
        return Freshness(status="CLOSED")
    if not data.observed_at or data.observed_at > at or not data.max_age or not data.policy_until:
        return Freshness(status="FRESHNESS_UNKNOWN")
    limits = [data.observed_at + data.max_age, data.policy_until, data.retain_until]
    if data.expires_at:
        limits.append(data.expires_at)
    if data.require_open:
        if (
            data.job_status != "OPEN"
            or not data.status_checked_at
            or data.status_checked_at > at
            or not data.status_max_age
        ):
            return Freshness(status="FRESHNESS_UNKNOWN")
        limits.append(data.status_checked_at + data.status_max_age)
    deadline = min(limits)
    return Freshness(status="STALE" if deadline <= at else "FRESH", valid_until=deadline)


def observation_status(
    row: Observation, at: datetime
) -> Literal["FRESH", "CLOSED", "STALE", "FRESHNESS_UNKNOWN"]:
    """Check a mapped version at snapshot time, or again immediately before delivery."""
    if row.job_status == "CLOSED" or (row.expires_at is not None and row.expires_at <= at):
        return "CLOSED"
    if row.valid_until is None or row.collected_at > at:
        return "FRESHNESS_UNKNOWN"
    return "STALE" if min(row.retain_until, row.valid_until) <= at else "FRESH"

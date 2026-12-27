"""P12 REST only. No fetching user-supplied links, publication bodies or third-party URLs."""

import math
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from search_engine.domain.freshness import FOUR_HOUR_FEED, FreshnessInput, calculate_freshness
from search_engine.domain.market import GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Cursors, Fault, Http

_API = "https://himalayas.app/jobs/api"
_GUID = re.compile(r"https://himalayas\.app(/companies/[a-zA-Z0-9_-]+/jobs/[a-zA-Z0-9_-]+)")
FIELDS = frozenset(
    {"source_url", "application_url", "attribution_url", "company_name", "location_requirements"}
)
_STATUS_TTL = timedelta(minutes=15)
type Status = Literal["OPEN", "CLOSED", "UNKNOWN"]


def _timestamp(number) -> datetime:
    if type(number) not in (int, float) or not math.isfinite(number) or number <= 0:
        raise ValueError("INVALID_TIMESTAMP")
    return datetime.fromtimestamp(number, UTC)


@dataclass(frozen=True, repr=False)
class _Card:
    guid: str
    title: str
    company: str
    application: str
    updated: datetime
    expires: datetime
    locations: tuple[str, ...] | None

    @classmethod
    def parse(cls, item) -> "_Card":
        if not isinstance(item, dict):
            raise TypeError("INVALID_CARD")
        guid, title, company, link = (
            item[key] for key in ("guid", "title", "companyName", "applicationLink")
        )
        if any(
            not isinstance(v, str) or not v.strip() or len(v) > 2048
            for v in (guid, title, company, link)
        ):
            raise ValueError("INVALID_FIELD")
        if not _GUID.fullmatch(guid) or link != guid + "?utm_source=api":
            raise ValueError("INVALID_LINK")
        normalize_title(title)
        if not company.isprintable():
            raise ValueError("INVALID_COMPANY")
        locations = None
        if "locationRestrictions" in item:
            values = item["locationRestrictions"]
            if not isinstance(values, list) or any(
                not isinstance(v, str) or not v.strip() or not v.isprintable() or len(v) > 256
                for v in values
            ):
                raise ValueError("INVALID_LOCATIONS")
            locations = tuple(dict.fromkeys(v.strip() for v in values))
        zones = item.get("timezoneRestrictions", [])
        if not isinstance(zones, list) or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in zones
        ):
            raise ValueError("INVALID_TIMEZONES")
        return cls(
            guid,
            title,
            company,
            link,
            _timestamp(item["pubDate"]),
            _timestamp(item["expiryDate"]),
            locations,
        )


class Himalayas:
    """One authorized account and one time-bounded poll. max_pages applies per phrase."""

    def __init__(
        self,
        http: Http,
        token: str | None = None,
        *,
        max_pages: int = 5,
        verify_status: bool = True,
        worldwide: bool = False,
        max_checks: int | None = None,
        include_locations: bool = True,
    ):
        if (http.route.provider_id, http.route.channel) != ("P12", "REST"):
            raise Fault("WRONG_ROUTE")
        if type(max_pages) is not int or not 1 <= max_pages <= 5:
            raise Fault("INVALID_CONFIG")
        if max_checks is not None and max_checks < 1:
            raise Fault("INVALID_CONFIG")
        self.worldwide, self.max_checks = worldwide, max_checks
        self._fields = FIELDS if include_locations else FIELDS - {"location_requirements"}
        self.http, self._token = http, token
        self.max_pages, self.verify_status = max_pages, verify_status

    def _status(self, guid: str) -> tuple[Status, _Card | None]:
        match = _GUID.fullmatch(guid)
        if not match:
            raise Fault("INVALID_GUID")
        self.http.authorize(self._fields)
        reply = self.http.get(_API + match[1], token=self._token, accepted=(200, 404, 410))
        if reply.status == 410:
            return "CLOSED", None
        if reply.status == 404:
            return "UNKNOWN", None
        try:
            current = _Card.parse(reply.json()["job"])
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            raise Fault("SCHEMA_ERROR") from None
        if current.guid != guid:
            raise Fault("SCHEMA_ERROR")
        return ("OPEN" if current.expires > self.http.clock() else "CLOSED"), current

    def status(self, guid: str) -> Status:
        return self._status(guid)[0]

    def search(self, phrases: tuple[str, ...]) -> Batch:
        if not phrases or any(not phrase.strip() for phrase in phrases):
            raise Fault("INVALID_PHRASES")
        return self._collect(tuple(dict.fromkeys(phrases)))

    def browse(self) -> Batch:
        return self._collect((None,))

    def _collect(self, phrases: tuple[str | None, ...]) -> Batch:
        start = len(self.http.attempts)
        received = invalid = duplicates = pages = 0
        truncated = False
        cards: dict[str, _Card] = {}
        for phrase in phrases:
            cursors, cursor = Cursors(), None
            for page in range(1, self.max_pages + 1):
                params = {"limit": 20}
                if phrase is not None:
                    params = {"q": phrase, "page": page, "sort": "recent"}
                    if self.worldwide:
                        params["worldwide"] = "true"
                elif cursor is not None:
                    params["cursor"] = cursor
                self.http.authorize(self._fields)
                path = _API + "/search" if phrase is not None else _API
                payload = self.http.get(path, params=params, token=self._token).json()
                jobs = payload.get("jobs")
                if not isinstance(jobs, list) or len(jobs) > 20:
                    raise Fault("SCHEMA_ERROR")
                pages += 1
                received += len(jobs)
                for item in jobs:
                    try:
                        card = _Card.parse(item)
                    except (KeyError, TypeError, ValueError, OSError, OverflowError):
                        invalid += 1
                        continue
                    if previous := cards.get(card.guid):
                        duplicates += 1
                        if previous.updated >= card.updated:
                            continue
                    cards[card.guid] = card
                if phrase is not None:
                    if not jobs:
                        break
                else:
                    if not payload.get("nextCursor"):
                        break
                    cursor = cursors.advance(payload["nextCursor"])
            else:
                truncated = True
        warnings = []
        if truncated:
            warnings.append("PAGE_LIMIT")
        if invalid:
            warnings.append("INVALID_CARD")
        observations = []
        pending = list(cards.values())
        skipped = checks = 0
        if self.max_checks is not None:
            # Prefer title hits, then jobs without a known residence restriction.
            # Final matching uses the verified card.
            terms = [normalize_title(term) for term in phrases if term]
            pending.sort(
                key=lambda c: (
                    not any(f" {term} " in f" {normalize_title(c.title)} " for term in terms),
                    bool(c.locations),
                )
            )
        for card in pending:
            status: Status = "UNKNOWN"
            if card.expires <= self.http.clock():
                status = "CLOSED"
            elif self.verify_status:
                if self.max_checks is not None and checks >= self.max_checks:
                    skipped += 1
                    continue
                checks += 1
                status, current = self._status(card.guid)
                if current:
                    # An omitted detail field cannot lift an explicit search restriction.
                    if current.locations is None and card.locations:
                        current = replace(current, locations=card.locations)
                    card = current
            if status == "UNKNOWN":
                warnings.append("STATUS_NOT_FOUND" if self.verify_status else "STATUS_UNVERIFIED")
            observations.append(self._map(card, status))
        if skipped:
            warnings.append("STATUS_LIMIT")
        self.http.authorize(self._fields)
        return Batch(
            tuple(observations),
            received,
            invalid,
            duplicates,
            pages,
            truncated,
            tuple(dict.fromkeys(warnings)),
            tuple(self.http.attempts[start:]),
            skipped,
        )

    def _map(self, card: _Card, status: Status) -> Observation:
        at = self.http.clock()
        until = self.http.authorize(self._fields)
        if not until or until <= at:
            raise Fault("NO_STORAGE_WINDOW")
        if status == "CLOSED" or card.expires <= at:
            # A closure only needs a short-lived key to invalidate previous versions.
            return Observation(
                route=self.http.route,
                source_key=card.guid,
                namespace="himalayas",
                job_title="[CLOSED]",
                job_market=(),
                market_reason="CLOSED",
                job_status="CLOSED",
                collected_at=at,
                retain_until=min(at + _STATUS_TTL, until),
                link_permitted=False,
            )
        geo = (
            (GeoEvidence(kind="WORLDWIDE", field="locationRestrictions"),)
            if card.locations == ()
            else ()
        )
        market = classify(geo)
        locations = card.locations if "location_requirements" in self._fields else None
        retention = min(until, card.expires)
        freshness = calculate_freshness(
            FreshnessInput(
                observed_at=at,
                max_age=FOUR_HOUR_FEED,
                job_status=status,
                retain_until=retention,
                policy_until=until,
                expires_at=card.expires,
                require_open=True,
                status_checked_at=at if status == "OPEN" else None,
                status_max_age=_STATUS_TTL,
            ),
            at,
        )
        return Observation(
            route=self.http.route,
            source_key=card.guid,
            namespace="himalayas",
            job_title=card.title,
            job_market=market.markets,
            market_reason=market.reason,
            eligible_scope="LIST" if card.locations else market.eligible_scope,
            location_requirements=locations,
            job_status=status,
            collected_at=at,
            valid_until=freshness.valid_until,
            retain_until=retention,
            expires_at=card.expires,
            updated_at=card.updated,
            source_url=card.guid,
            attribution_url="https://himalayas.app",
            company_name=card.company,
            application_url=card.application,
        )

"""Single-page Remote OK feed for the local stand. Never follow application links."""

import json
import re
from datetime import UTC, datetime

from iso3166 import countries

from search_engine.domain.freshness import FOUR_HOUR_FEED
from search_engine.domain.market import ISO2, GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Fault, Http

ORIGIN = "https://remoteok.com"
FIELDS = frozenset(
    {
        "source_url",
        "application_url",
        "company_name",
        "attribution_url",
        "job_location",
        "work_format",
    }
)
_JOB = re.compile(r"https://(?ai:remoteok\.com)/remote-jobs/remote-[a-z0-9_-]+-([1-9][0-9]{0,18})")
_COUNTRIES = {c.name.casefold(): c.alpha2 for c in countries}
_COUNTRIES.update(
    {"russia": "RU", "united states": "US", "usa": "US", "uk": "GB", "united kingdom": "GB"}
)


def valid_job(url, *, key=None):
    if not isinstance(url, str) or len(url) > 2048:
        return False
    match = _JOB.fullmatch(url)
    return bool(match and (key is None or match[1] == key))


def _field(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError
    text = " ".join(value.split())
    if len(text) > 256 or not text.isprintable() or "://" in text or "@" in text:
        raise ValueError
    return text or None


def _geography(location):
    place = (location or "").lstrip("🌍🌎🌏 ")
    if place.casefold() == "worldwide":
        return (GeoEvidence(kind="WORLDWIDE", field="remoteok.location"),)
    flag = re.match(r"^[🇦-🇿]{2}", place)
    if flag:
        place = place[2:].strip()
    code = place if place in ISO2 else _COUNTRIES.get(place.casefold())
    if code:
        # A flag encodes two letters as Unicode regional indicators.
        if flag and flag[0] != "".join(chr(ord("🇦") + ord(c) - ord("A")) for c in code):
            return (GeoEvidence(kind="CONFLICT", field="remoteok.location"),)
        return (GeoEvidence(kind="HIRING", field="remoteok.location", countries=(code,)),)
    return ()


def _published(item, at):
    stamp, epoch = item.get("date"), item.get("epoch")
    if stamp not in (None, ""):
        date = datetime.fromisoformat(stamp)
    elif epoch not in (None, ""):
        if type(epoch) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", str(epoch)):
            raise ValueError
        date = datetime.fromtimestamp(int(epoch), UTC)
    else:
        return None
    if date.utcoffset() is None or date > at:
        raise ValueError
    return date.astimezone(UTC)


def _observation(item, route, at, until):
    url, key = item["url"], item["id"]
    if type(key) not in (int, str) or not valid_job(url, key=str(key)):
        raise ValueError
    title = _field(item["position"])
    if not title:
        raise ValueError
    normalize_title(title)
    location = _field(item.get("location"))
    market = classify(_geography(location))
    return Observation(
        route=route,
        source_key=str(key),
        source_url=url,
        application_url=url,
        attribution_url=ORIGIN,
        job_title=title,
        company_name=_field(item.get("company")),
        work_format="REMOTE",
        job_location=location,
        job_market=market.markets,
        market_reason=market.reason,
        published_at=_published(item, at),
        collected_at=at,
        valid_until=until,
        retain_until=until,
    )


def read_remoteok(http: Http, *, check_access=None) -> Batch:
    if (http.route.provider_id, http.route.channel) != ("ROK", "REST"):
        raise Fault("WRONG_ROUTE")
    end = http.authorize(FIELDS)
    if end is None:
        raise Fault("POLICY_BLOCKED")
    if check_access:
        check_access()
    start = len(http.attempts)
    reply = http.get(ORIGIN + "/api")
    at = http.clock()
    if check_access:
        check_access()
    try:
        jobs = json.loads(reply.content)
    except (ValueError, RecursionError):
        raise Fault("REMOTEOK_FORMAT") from None
    if not isinstance(jobs, list) or not jobs:
        raise Fault("REMOTEOK_FORMAT")
    # The leading notice is metadata, never a listing or an authorization grant.
    if isinstance(jobs[0], dict) and "legal" in jobs[0] and "id" not in jobs[0]:
        jobs = jobs[1:]
    if len(jobs) > 1000:
        raise Fault("REMOTEOK_FORMAT")
    until = min(end, at + FOUR_HOUR_FEED)
    rows = {}
    invalid = 0
    for job in jobs:
        try:
            row = _observation(job, http.route, at, until)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            invalid += 1
            continue
        rows.setdefault(row.source_key, row)
    if not rows:
        raise Fault("REMOTEOK_FORMAT")
    return Batch(
        observations=tuple(rows.values()),
        received=len(jobs),
        invalid=invalid,
        duplicates=len(jobs) - invalid - len(rows),
        pages=1,
        truncated=False,
        warnings=("INVALID_CARD",) if invalid else (),
        attempts=tuple(http.attempts[start:]),
    )

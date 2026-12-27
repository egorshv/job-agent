"""Read only configured employers' public job boards through the gated transport."""

import re
from datetime import UTC, datetime, timedelta

from iso3166 import countries

from search_engine.domain.freshness import FOUR_HOUR_FEED
from search_engine.domain.market import ISO2, GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Fault, Http

BOARD_INTERVAL = timedelta(hours=4)

FIELDS = frozenset(
    {
        "source_url",
        "application_url",
        "attribution_url",
        "company_name",
        "job_location",
        "work_format",
    }
)

_API = {
    "P16": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "P17": "https://api.lever.co/v0/postings/{slug}?mode=json&skip={skip}&limit=100",
    "P18": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}
_SLUG = r"(?P<slug>[a-zA-Z0-9][a-zA-Z0-9_-]{0,99})"
_UUID = r"(?P<id>[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
_COUNTRIES = {country.name.casefold(): country.alpha2 for country in countries}
_COUNTRIES.update({"united states": "US", "united kingdom": "GB", "russia": "RU"})
_LISTINGS = {
    "P16": re.compile(
        rf"(?P<board>https://(?:job-boards|boards)\.greenhouse\.io/{_SLUG})"
        r"/jobs/(?P<id>[1-9][0-9]{0,18})(?:\?gh_jid=(?P=id))?"
    ),
    "P17": re.compile(rf"(?P<board>https://jobs\.lever\.co/{_SLUG})/{_UUID}"),
    "P18": re.compile(rf"(?P<board>https://jobs\.ashbyhq\.com/{_SLUG})/{_UUID}"),
}
# Only failures confined to the current board are recoverable. A policy change,
# loss of permission, quota exhaustion or 429 aborts the entire read.
_BOARD_ERRORS = {
    "HTTP_ERROR",
    "UNAVAILABLE",
    "NETWORK_ERROR",
    "TIMEOUT",
    "TRUNCATED",
    "REDIRECT_BLOCKED",
    "INVALID_CONTENT_TYPE",
    "INVALID_LENGTH",
    "BODY_LIMIT",
    "ENCODING_BLOCKED",
    "INVALID_JSON",
    "SCHEMA_ERROR",
}


def listing(provider, url):
    if isinstance(url, str) and provider in _LISTINGS:
        return _LISTINGS[provider].fullmatch(url)
    return None


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError
    value = " ".join(value.split())
    if not value.isprintable():
        raise ValueError
    return value


def _timestamp(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if stamp.utcoffset() is not None:
            return stamp
    return None


def _object(value):
    return value if isinstance(value, dict) else {}


def _observation(route, slug, company, item, at, until):
    provider = route.provider_id
    published = updated = country = work = None
    country_field = "country"
    if provider == "P16":
        link = item["absolute_url"]
        title = item["title"]
        location = _object(item.get("location")).get("name")
        updated = _timestamp(item.get("updated_at"))
    elif provider == "P17":
        link = item["hostedUrl"]
        title = item["text"]
        categories = _object(item.get("categories"))
        location = categories.get("location")
        work = {"on-site": "ONSITE", "hybrid": "HYBRID", "remote": "REMOTE"}.get(
            item.get("workplaceType")
        )
        country = item.get("country")
        created = item.get("createdAt")
        # Lever timestamps are in milliseconds. Never interpret seconds as 1970.
        if type(created) is int and 10**12 <= created <= at.timestamp() * 1000:
            published = datetime.fromtimestamp(created / 1000, UTC)
    else:
        link = item["jobUrl"]
        title = item["title"]
        location = item.get("location")
        # Ashby marks both Hybrid and Remote jobs with isRemote=true.
        work = {"OnSite": "ONSITE", "Hybrid": "HYBRID", "Remote": "REMOTE"}.get(
            item.get("workplaceType")
        )
        country_field = "address.postalAddress.addressCountry"
        address = _object(item.get("address"))
        country = _object(address.get("postalAddress")).get("addressCountry")
        if isinstance(country, str):
            country = _COUNTRIES.get(country.casefold(), country)
        published = _timestamp(item.get("publishedAt"))

    match = listing(provider, link)
    if not match or match["slug"] != slug:
        raise ValueError
    # Ashby may supply a posting UUID only in jobUrl.
    key = item.get("id", match["id"] if provider == "P18" else None)
    if provider == "P16" and type(key) is int:
        key = str(key)
    if not isinstance(key, str) or key != match["id"]:
        raise ValueError
    title = _text(title)
    normalize_title(title)
    evidence = ()
    if (
        work in {"ONSITE", "HYBRID"}
        and isinstance(country, str)
        and country.isascii()
        and country.upper() in ISO2
    ):
        evidence = (
            GeoEvidence(kind="WORKSITE", field=country_field, countries=(country.upper(),)),
        )
    market = classify(evidence)
    return Observation(
        route=route,
        source_key=f"{slug}:{match['id']}",
        job_title=title,
        company_name=company,
        job_location=_text(location) if location else None,
        work_format=work,
        job_market=market.markets,
        market_reason=market.reason,
        source_url=link,
        application_url=link,
        attribution_url=match["board"],
        published_at=published,
        updated_at=updated,
        collected_at=at,
        valid_until=until,
        retain_until=until,
    )


def _page(http, access, slug, skip, check_access):
    provider = http.route.provider_id
    check_access()
    http.authorize(FIELDS)
    if access.approved_until <= http.clock():
        raise Fault("POLICY_BLOCKED")
    try:
        reply = http.get(_API[provider].format(slug=slug, skip=skip))
    finally:
        check_access()
    end = http.authorize(FIELDS)
    at = http.clock()
    if not end or min(end, access.approved_until) <= at:
        raise Fault("NO_STORAGE_WINDOW")
    jobs = reply.json_array() if provider == "P17" else reply.json().get("jobs")
    if not isinstance(jobs, list) or (provider == "P17" and len(jobs) > 100):
        raise Fault("SCHEMA_ERROR")
    # Ashby can unlist a posting. Even an old snapshot must expire before a new poll.
    lifetime = BOARD_INTERVAL if provider == "P18" else FOUR_HOUR_FEED
    return jobs, at, min(end, access.approved_until, at + lifetime)


def _hidden_ashby_keys(jobs, slug):
    """A private entry overrides any public copy in this board, in either order."""
    hidden = set()
    for item in jobs:
        if not isinstance(item, dict) or item.get("isListed") is not False:
            continue
        if "jobUrl" in item:
            match = listing("P18", item["jobUrl"])
            if not match or match["slug"] != slug:
                continue
            key = match["id"]
        else:
            key = item.get("id")
            if not isinstance(key, str) or not re.fullmatch(_UUID, key):
                continue
        hidden.add(f"{slug}:{key}".lower())
    return hidden


def _board(http, access, slug, company, check_access):
    provider = http.route.provider_id
    rows = {}
    invalid = duplicates = 0
    for page in range(1, 4):
        jobs, at, until = _page(http, access, slug, (page - 1) * 100, check_access)
        hidden = _hidden_ashby_keys(jobs, slug) if provider == "P18" else set()
        for item in jobs:
            if not isinstance(item, dict):
                invalid += 1
                continue
            if provider == "P18" and item.get("isListed") is False:
                continue
            try:
                if provider == "P18" and item.get("isListed") is not True:
                    raise ValueError
                row = _observation(http.route, slug, company, item, at, until)
            except (KeyError, ValueError, TypeError):
                invalid += 1
                continue
            if row.source_key.lower() in hidden:
                continue
            if row.source_key in rows:
                duplicates += 1
            rows[row.source_key] = row
        if provider != "P17" or len(jobs) < 100:
            break
    if not rows and invalid:
        raise Fault("SCHEMA_ERROR")
    return rows.values(), invalid, duplicates, page, provider == "P17" and len(jobs) == 100


def read_boards(http: Http, access, *, check_access) -> Batch:
    if http.route.channel != "REST" or http.route.provider_id not in _API:
        raise Fault("WRONG_ROUTE")
    start = len(http.attempts)
    observations = []
    warnings = []
    invalid = duplicates = pages = 0
    truncated = False
    for index, (slug, company) in enumerate(access.boards.items(), start=1):
        try:
            rows, bad, repeated, count, limited = _board(http, access, slug, company, check_access)
        except Fault as exc:
            if exc.code not in _BOARD_ERRORS or exc.retry_after is not None:
                raise
            if not pages and index == len(access.boards):
                raise
            warnings.append(f"BOARD_SKIPPED_{index}")
            continue
        observations.extend(rows)
        invalid += bad
        duplicates += repeated
        pages += count
        truncated |= limited
    check_access()
    http.authorize(FIELDS)
    if invalid:
        warnings.append("INVALID_CARD")
    if truncated:
        warnings.append("BOARD_PAGE_LIMIT")
    return Batch(
        tuple(observations),
        len(observations) + invalid + duplicates,
        invalid,
        duplicates,
        pages,
        truncated,
        tuple(warnings),
        tuple(http.attempts[start:]),
    )

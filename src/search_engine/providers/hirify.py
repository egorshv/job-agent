"""P02. Interactive Agent API searches, restricted to approved career sites."""

import re
from datetime import timedelta

from search_engine.domain.freshness import FOUR_HOUR_FEED
from search_engine.domain.market import classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Fault

ORIGIN = "https://hirify.me"
FIELDS = frozenset({"source_url", "application_url", "attribution_url", "work_format"})
_API = "https://api.hirify.me/api/agent/"
_PER_PAGE = 20
_JOB = re.compile(r"https://hirify\.me/jobs/[a-z0-9][a-z0-9_-]{0,255}")


def valid_job(url):
    return bool(_JOB.fullmatch(url))


def _budget(data, path):
    # OpenAPI leaves account.status.data open. Pin the shared request quota
    # explicitly instead of mistaking the read, reveal or application limits for it.
    for key in path.split("."):
        if not isinstance(data, dict):
            raise Fault("HIRIFY_BUDGET")
        data = data.get(key)
    if (
        not isinstance(data, dict)
        or data.get("action", "agent_data_requests") != "agent_data_requests"
    ):
        raise Fault("HIRIFY_BUDGET")
    remaining = data.get("remaining")
    if type(remaining) is not int or remaining < 0:
        raise Fault("HIRIFY_BUDGET")
    return remaining


def _check_sources(data, sources):
    # This is an additional drift check. The operator confirms the meaning of
    # the selected codes against the authenticated guide and preview at setup.
    guide = data.get("guide") if isinstance(data, dict) else None
    if not isinstance(guide, str):
        raise Fault("ORIGIN_ISOLATION_REQUIRED")
    for section in re.split(r"\n\s*\n", guide):
        tokens = set(re.findall(r"[a-zA-Z0-9_-]+", section))
        if {"sources", *sources} <= tokens:
            return
    raise Fault("ORIGIN_ISOLATION_REQUIRED")


def _page(payload, page):
    cards, meta = payload.get("data"), payload.get("meta")
    if not isinstance(cards, list) or not isinstance(meta, dict):
        raise Fault("SCHEMA_ERROR")
    total = meta.get("total")
    if (
        type(total) is not int
        or total < 0
        or type(meta.get("page")) is not int
        or meta["page"] != page
        or type(meta.get("per_page")) is not int
        or meta["per_page"] != _PER_PAGE
        or len(cards) != min(_PER_PAGE, max(0, total - (page - 1) * _PER_PAGE))
    ):
        raise Fault("SCHEMA_ERROR")
    return cards, page * _PER_PAGE < total


def _observation(card, route, at, until):
    if not isinstance(card, dict):
        raise TypeError
    key, slug, title = card.get("vacancy_id"), card.get("slug"), card.get("title")
    if type(key) is not int or not 0 < key < 2**63 or not isinstance(slug, str):
        raise ValueError
    url = ORIGIN + "/jobs/" + slug
    if not valid_job(url) or not isinstance(title, str) or len(title) > 512:
        raise ValueError
    title = " ".join(title.split())
    normalize_title(title)
    # 'regions', remote_type and the career-site group do not prove a hiring country.
    market = classify(())
    formats = card.get("work_format")
    return Observation(
        route=route,
        namespace="hirify",
        source_key=str(key),
        job_title=title,
        job_market=market.markets,
        market_reason=market.reason,
        work_format="REMOTE" if formats == ["remote"] else None,
        source_url=url,
        application_url=url,
        attribution_url=ORIGIN,
        collected_at=at,
        valid_until=until,
        retain_until=until,
    )


class Hirify:
    """One local worker per key. A 429 pauses all phrases for this session."""

    def __init__(self, access, check_access):
        self.access = access
        self.check_access = check_access
        self.retry_at = None

    def _get(self, http, path, params=None):
        self.check_access()
        http.authorize(FIELDS)
        try:
            reply = http.get(
                _API + path, params=params, token=self.access.api_key.get_secret_value()
            )
        except Fault as exc:
            if exc.status == 429:
                # Without a usable Retry-After, stop for the rest of the local session.
                delay = exc.retry_after if exc.retry_after is not None else 86400
                self.retry_at = http.clock() + timedelta(seconds=min(delay, 86400))
            raise
        self.check_access()
        payload = reply.json()
        if payload.get("ok") is not True or "data" not in payload:
            raise Fault("SCHEMA_ERROR")
        return payload

    def search(self, http, phrases):
        if (http.route.provider_id, http.route.channel) != ("P02", "REST"):
            raise Fault("WRONG_ROUTE")
        if not 1 <= len(phrases) <= 3 or not all(p.strip() for p in phrases):
            raise Fault("INVALID_PHRASES")
        if self.retry_at and http.clock() < self.retry_at:
            raise Fault("RATE_LIMITED")
        account = self._get(http, "me")["data"]
        remaining = _budget(account, self.access.request_budget_path)
        if not remaining:
            raise Fault("BUDGET_EXHAUSTED")
        guide = self._get(http, "filters/guide", {"section": "filters"})["data"]
        sources = tuple(self.access.sources.values())
        _check_sources(guide, sources)

        rows = {}
        received = invalid = duplicates = pages = 0
        warnings = set()
        for phrase in dict.fromkeys(phrases):
            for page in range(1, self.access.max_pages + 1):
                if pages >= remaining:
                    warnings.add("BUDGET_EXHAUSTED")
                    break
                params = {
                    "search": phrase,
                    "params": "title",
                    "sources": ",".join(sources),
                    "mode": "compact",
                    "page": page,
                    "per_page": _PER_PAGE,
                }
                cards, more = _page(self._get(http, "vacancies", params), page)
                at = http.clock()
                end = http.authorize(FIELDS)
                if not end or end <= at:
                    raise Fault("NO_STORAGE_WINDOW")
                until = min(end, at + FOUR_HOUR_FEED)
                pages += 1
                received += len(cards)
                for card in cards:
                    try:
                        row = _observation(card, http.route, at, until)
                    except (TypeError, ValueError):
                        invalid += 1
                        continue
                    if row.source_key in rows:
                        duplicates += 1
                    rows[row.source_key] = row
                if not more:
                    break
            else:
                warnings.add("HIRIFY_PAGE_LIMIT")
        self.check_access()
        return Batch(
            tuple(rows.values()),
            received,
            invalid,
            duplicates,
            pages,
            bool(warnings),
            tuple(sorted(warnings | ({"INVALID_CARD"} if invalid else set()))),
            tuple(http.attempts),
        )

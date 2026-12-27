"""Offline contracts for the local Hirify Agent API search."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers.hirify import Hirify
from search_engine.providers.local_jobs import valid_listing
from search_engine.stand.sources import HirifyAccess
from search_engine.transport.http import Fault, Http

NOW = datetime(2026, 12, 26, tzinfo=UTC)
ROUTE = Route(provider_id="P02", channel="REST", policy_revision="fixture")
API = "https://api.hirify.me/api/agent/"
SETTINGS = {
    "basis": "test-access",
    "approved_until": NOW + timedelta(days=1),
    "api_key": "fixture-key",
    "verified_career_sites_only": True,
    "sources": {"Global": "global", "Ru-global": "ru_global"},
    "request_budget_path": "quota.requests",
    "max_pages": 2,
}


def response(data, **meta):
    return httpx.Response(200, json={"ok": True, "data": data, "meta": meta})


def account(remaining=10):
    return response({"quota": {"requests": {"remaining": remaining}, "reveal": {"remaining": 99}}})


def guide():
    return response({"guide": "Filter guide\n\nsources: global, ru_global\n\nOther filters"})


def card(key):
    return {"vacancy_id": key, "slug": f"{key}-engineer", "title": "Python Engineer"}


def page(cards, total=None, number=1):
    return response(
        cards, page=number, per_page=20, total=total if total is not None else len(cards)
    )


class Server:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []
        self.now = NOW

    def respond(self, request):
        assert request.method == "GET" and request.url.host == "api.hirify.me"
        assert request.headers["authorization"] == "Bearer fixture-key"
        assert "fixture-key" not in str(request.url)
        self.calls.append((request.url.path, dict(request.url.params)))
        return next(self.replies)

    def http(self):
        return Http(
            "owner",
            ROUTE,
            Policy.synthetic("owner", [ROUTE], NOW),
            lambda: self.now,
            lambda _: True,
            transport=httpx.MockTransport(self.respond),
        )


def reader(check_access=lambda: None, **settings):
    return Hirify(HirifyAccess(**(SETTINGS | settings)), check_access)


def test_titles_only_pagination_and_duplicate_ids():
    first = [card(i) for i in range(1, 21)]
    server = Server(account(), guide(), page(first, 21), page([card(21)], 21, 2), page([card(1)]))
    with server.http() as http:
        batch = reader().search(http, ("python", "engineer", "python"))
    assert server.calls[:2] == [
        ("/api/agent/me", {}),
        ("/api/agent/filters/guide", {"section": "filters"}),
    ]
    assert server.calls[2:] == [
        (
            "/api/agent/vacancies",
            {
                "search": phrase,
                "sources": "global,ru_global",
                "params": "title",
                "mode": "compact",
                "page": number,
                "per_page": "20",
            },
        )
        for phrase, number in (("python", "1"), ("python", "2"), ("engineer", "1"))
    ]
    assert batch.received == 22 and batch.duplicates == 1 and batch.pages == 3
    assert len(batch.attempts) == 5 and not batch.truncated
    assert len(batch.observations) == 21
    row = batch.observations[0]
    assert row.source_key == "1" and row.job_status == "UNKNOWN"
    assert row.valid_until == row.retain_until == NOW + timedelta(hours=8)
    assert row.application_url == row.source_url == "https://hirify.me/jobs/1-engineer"
    assert valid_listing("P02", row.source_url, row.attribution_url)


@pytest.mark.parametrize(
    "settings",
    [
        {"sources": {}},
        {"sources": {"Telegram": "example"}},
        {"sources": {"Global": "global", "Ru-global": "telegram"}},
        {"sources": {"Global": "hirify"}},
        {"sources": {"Global": "global", "Ru-global": "global"}},
        {"sources": {"Global": "global,telegram"}},
        {"sources": {"Global": "all"}},
        {"verified_career_sites_only": False},
        {"api_key": "bad\nheader"},
        {"max_pages": 4},
        {"request_budget_path": ""},
        {"base_url": "https://example.org"},
    ],
)
def test_forbid_unapproved_settings(settings):
    with pytest.raises(ValueError):
        reader(**settings)


@pytest.mark.parametrize(
    "replies, code",
    [
        ([account(0)], "BUDGET_EXHAUSTED"),
        ([account(False)], "HIRIFY_BUDGET"),
        ([response({"quota": {"read": {"remaining": 10}}})], "HIRIFY_BUDGET"),
        (
            [account(), response({"guide": "sources: ru_global\n\nremote: global"})],
            "ORIGIN_ISOLATION_REQUIRED",
        ),
        ([account(), response({})], "ORIGIN_ISOLATION_REQUIRED"),
        ([httpx.Response(403)], "ACCESS_DENIED"),
        ([httpx.Response(401)], "ACCESS_DENIED"),
        ([httpx.Response(302, headers={"Location": "https://example.org"})], "REDIRECT_BLOCKED"),
        ([account(), guide(), httpx.Response(200, json={"ok": False, "data": []})], "SCHEMA_ERROR"),
        ([account(), guide(), page([card(1)], 21)], "SCHEMA_ERROR"),
        ([account(), guide(), page([], number=2)], "SCHEMA_ERROR"),
    ],
)
def test_fail_closed(replies, code):
    server = Server(*replies)
    with server.http() as http, pytest.raises(Fault, match=code):
        reader().search(http, ("engineer",))
    assert len(server.calls) == len(replies)


@pytest.mark.parametrize(
    "remaining, max_pages, code", [(1, 2, "BUDGET_EXHAUSTED"), (10, 1, "HIRIFY_PAGE_LIMIT")]
)
def test_partial_coverage(remaining, max_pages, code):
    server = Server(account(remaining), guide(), page([card(i) for i in range(1, 21)], 21))
    with server.http() as http:
        batch = reader(max_pages=max_pages).search(http, ("engineer",))
    assert len(batch.observations) == 20 and batch.truncated and code in batch.warnings


def test_skip_unsafe_cards_and_ignore_unrelated_payload():
    bad = [None, card(True), card(3) | {"title": "\0"}]
    bad += [card(4) | {"slug": s} for s in ("../redirect", "job?key=1", "https://example.org", "")]
    row = card(1) | {
        "description": "secret-text",
        "regions": [{"name": "Russia"}],
        "application_url": "https://example.org",
        "company_masked": True,
    }
    server = Server(account(), guide(), page([*bad, row]))
    with server.http() as http:
        batch = reader().search(http, ("engineer",))
    assert batch.invalid == len(bad) and "INVALID_CARD" in batch.warnings
    (item,) = batch.observations
    assert not item.job_market and item.company_name is None
    assert "secret-text" not in item.model_dump_json()
    assert item.application_url == "https://hirify.me/jobs/1-engineer"


@pytest.mark.parametrize(
    "headers,error",
    [
        ({"Retry-After": "60"}, {}),
        ({}, {"retry_after": 60}),
        ({}, {"quota": {"reset_at": (NOW + timedelta(minutes=1)).isoformat()}}),
    ],
)
def test_429_stops_other_queries_until_reset(headers, error):
    server = Server(
        account(),
        guide(),
        httpx.Response(429, headers=headers, json={"ok": False, "error": error}),
        account(),
        guide(),
        page([]),
    )
    client = reader()
    for term in ("python", "engineer"):
        with server.http() as http, pytest.raises(Fault, match="RATE_LIMITED"):
            client.search(http, (term,))
    assert len(server.calls) == 3
    server.now += timedelta(minutes=1)
    with server.http() as http:
        assert not client.search(http, ("engineer",)).observations


def test_access_change_during_search_stops_before_next_page():
    server = Server(account(), guide(), page([card(i) for i in range(1, 21)], 21))

    def check_access():
        if len(server.calls) >= 3:
            raise Fault("RESTART_REQUIRED")

    with server.http() as http, pytest.raises(Fault, match="RESTART_REQUIRED"):
        reader(check_access).search(http, ("python",))


def test_bearer_never_sent_to_another_host_or_unsupported_operation():
    server = Server()
    with server.http() as http:
        for url in (
            "https://other.example/api/agent/me",
            API + "feeds",
            API + "vacancies",
            API + "vacancies/1",
            API + "vacancies/1/reveal",
        ):
            with pytest.raises(Fault, match="INVALID_URL|HOST_BLOCKED"):
                http.get(url, token="fixture-key")
    assert not server.calls

"""Offline P13 format, permission boundaries and link safety."""

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers import Registry
from search_engine.providers.local_jobs import valid_listing
from search_engine.providers.remocate import ORIGIN, decode_digest, read_catalog
from search_engine.stand.sources import RemocateCatalog, RemocateMail
from search_engine.transport.http import Fault, Http
from search_engine.transport.mail import Gmail

NOW = datetime(2026, 12, 27, tzinfo=UTC)
HTML = Route(provider_id="P13", channel="HTML", policy_revision="test")
EMAIL = Route(provider_id="P13", channel="EMAIL", policy_revision="test")
SETTINGS = {"approved_until": NOW + timedelta(hours=2), "basis": "local-test"}
ACCESS = RemocateCatalog(**SETTINGS, channel="HTML", category="development")


def client(respond, route=HTML):
    return Http(
        "owner",
        route,
        Policy.synthetic("owner", [route], NOW),
        lambda: NOW,
        lambda _: True,
        transport=httpx.MockTransport(respond),
    )


def test_routes_disabled_by_default_and_no_automatic_reserve():
    for route in (HTML, EMAIL):
        with pytest.raises(ValueError):
            Registry.authorized(route)
        manifest = next(
            p for p in Registry.local_pilot(route).describe() if p["provider_id"] == "P13"
        )
        assert not manifest["production_enabled"]
        assert [e["channel"] for e in manifest["endpoints"] if e["pilot"]] == [route.channel]
    with (
        client(lambda _: pytest.fail(), EMAIL) as http,
        pytest.raises(Fault, match="INVALID_CONFIG"),
    ):
        Gmail(
            http,
            token="example",
            label="jobs/hh",
            sender="news@remocate.app",
            profile_units=10,
            label_units=10,
        )


def test_config_and_request_boundaries():
    for changes in (
        {"category": "../jobs"},
        {"category": "dev?key=x"},
        {"max_pages": 0},
        {"max_pages": 6},
        {"channel": "EMAIL"},
        {"sender": "owner@example.org"},
    ):
        with pytest.raises(ValueError):
            RemocateCatalog.model_validate(ACCESS.model_dump() | changes)
    for changes in (
        {"verified_mail_filter": False},
        {"verified_mail_filter": 1},
        {"sender": "news@remocate.app.example"},
        {"sender": "owner@hh.ru"},
        {"category": "development"},
        {"channel": "HTML"},
    ):
        with pytest.raises(ValueError):
            RemocateMail.model_validate(
                SETTINGS
                | {
                    "channel": "EMAIL",
                    "mailbox": "owner@example.org",
                    "sender": "news@remocate.app",
                    "verified_mail_filter": True,
                    "subscription_revision": "v1",
                }
                | changes
            )
    with client(lambda _: pytest.fail()) as http:
        for path in ["/jobs/python", "/job-categories/dev?key=x", "/job-categories/dev?page=0"]:
            with pytest.raises(Fault, match="INVALID_URL"):
                http.get(ORIGIN + path)
        with pytest.raises(Fault, match="INVALID_URL"):
            http.get(ORIGIN + "/job-categories/dev", token="example")
        assert not http.attempts


@pytest.mark.parametrize(
    "badge,market,remote,relocation",
    [
        ("Remote", (), "REMOTE", None),
        ("Remote Germany", (), "REMOTE", None),
        ("Remote🌎 World", ("INTERNATIONAL",), "REMOTE", None),
        ("Remote &amp; Relocation Serbia", ("INTERNATIONAL",), "REMOTE", True),
        ("Relocation", (), None, True),
        ("Relocation Russia", ("RU",), None, True),
        ("Hiring: RU", ("RU",), None, None),
        ("Relocation Poland</span><span>Hiring: RU", (), None, True),
        ("", (), None, None),
    ],
)
def test_territory_requires_explicit_evidence(badge, market, remote, relocation):
    html = f'''<a href="{ORIGIN}/jobs/dev"><h2><b>Remote</b> Python &amp; C++</h2>
        <p>Relocation USA</p><span>{badge}</span></a>'''
    url, card = next(iter(decode_digest("text/html", html).items()))
    row = card.observation(EMAIL, url, NOW, NOW + timedelta(days=1))
    assert row.job_title == "Remote Python & C++" and row.company_name == "Relocation USA"
    assert row.job_market == market and row.work_format == remote
    assert row.relocation_required is relocation and row.job_status == "UNKNOWN"


def test_catalog_stops_at_end_and_restarts_at_first_page():
    first = '<a href="/jobs/one"><h2>Go Engineer</h2></a><link rel="next" href="?page=2">'
    last = '<a href="/jobs/two"><h2>QA Engineer</h2></a><a href="?page=1">Previous</a>'
    calls = []

    def respond(request):
        calls.append(request.url.raw_path)
        return httpx.Response(200, html=last if request.url.query else first)

    for _ in range(2):
        with client(respond) as http:
            batch = read_catalog(http, ACCESS, check_access=lambda: None)
            assert not batch.truncated and not batch.replace_feed
            assert batch.pages == batch.received == 2
            assert json.loads(batch.cursor)["pages"] == [1, 2]
            assert all(row.valid_until == NOW + timedelta(days=1) for row in batch.observations)
    assert calls == [b"/job-categories/development", b"/job-categories/development?page=2"] * 2


def test_digest_canonical_links_only_and_no_fallback_on_template_drift():
    url = ORIGIN + "/jobs/backend-engineer"
    cards = decode_digest(
        "text/plain",
        f"Python Developer\n{url}?utm_source=mail\nView job — {url}\nEngineer — https://remocate.app/jobs/other",
    )
    assert list(cards) == [url, ORIGIN + "/jobs/other"]
    assert cards[url].title == "Python Developer"
    assert valid_listing("P13", url, ORIGIN) and not valid_listing("P13", url, "https://hh.ru")
    for link in [
        "https://www.remocate.app.example/jobs/dev",
        "https://www.remocate.app@evil.org/jobs/dev",
        "http://www.remocate.app/jobs/developer",
        "/jobs/dev",
        ORIGIN + "/jobs/dev%2f..",
        url + "?token=private",
        url + "/apply",
    ]:
        assert not valid_listing("P13", link, ORIGIN)
        with pytest.raises(ValueError):
            decode_digest("text/html", f'<a href="{link}">Python Developer</a>')
    with pytest.raises(ValueError):
        decode_digest("text/html", f'<a href="{url}">Apply now</a>')


def test_digest_link_only_is_distinct_from_an_unknown_template():
    url = ORIGIN + "/job-categories/development"
    assert not valid_listing("P13", url, ORIGIN)
    assert decode_digest("text/html", f'<a href="{url}">View jobs</a>') == {}
    assert decode_digest("text/plain", f"View jobs — {url}") == {}
    with pytest.raises(ValueError):
        decode_digest("text/plain", "View jobs — https://example.org/other")

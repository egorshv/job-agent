"""Remote OK local-only feed, using synthetic responses and a fixed clock."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers import Registry
from search_engine.providers.local_jobs import valid_listing
from search_engine.providers.remoteok import read_remoteok
from search_engine.transport.http import Fault, Http

NOW = datetime(2026, 12, 27, tzinfo=UTC)
ROUTE = Route(provider_id="ROK", channel="REST", policy_revision="test")
ORIGIN = "https://remoteok.com"
URL = ORIGIN + "/remote-jobs/remote-python-developer-example-42"
JOB = {
    "id": "42",
    "position": "Python Developer",
    "company": "Example",
    "location": "Worldwide",
    "date": "2026-12-27T01:00:00+02:00",
    "url": URL,
    "apply_url": "https://external.example.org/apply",
    "description": "ignored",
}


def client(respond, *, policy=None, reserve=lambda _: True):
    return Http(
        "owner",
        ROUTE,
        policy or Policy.synthetic("owner", [ROUTE], NOW),
        lambda: NOW,
        reserve,
        transport=httpx.MockTransport(respond),
    )


def test_stand_only_and_fixed_request():
    assert all(p["provider_id"] != "ROK" for p in Registry().describe())
    with pytest.raises(ValueError):
        Registry.authorized(ROUTE)
    with pytest.raises(ValueError):
        Registry.local_pilot(ROUTE.model_copy(update={"channel": "HTML"}))
    (manifest,) = Registry.local_pilot(ROUTE).describe()
    assert not manifest["production_enabled"]
    (endpoint,) = manifest["endpoints"]
    assert endpoint["pilot"] and endpoint["capability"] == "FEED"
    with client(lambda _: pytest.fail()) as http:
        for path in ["/", "/api?tag=python", "/api/", "/remote-jobs/remote-dev-42"]:
            with pytest.raises(Fault, match="INVALID_URL"):
                http.get(ORIGIN + path)
        with pytest.raises(Fault, match="INVALID_URL"):
            http.get(ORIGIN + "/api", token="test")
        with pytest.raises(Fault, match="HOST_BLOCKED"):
            http.get("https://remoteok.com.example.org/api")
        assert not http.attempts


@pytest.mark.parametrize("host", ["remoteok.com", "RemoteOK.com", "REMOTEOK.COM"])
def test_mapping_keeps_id_and_direct_link_only(host):
    url = URL.replace("remoteok.com", host)
    item = JOB | {"url": url}

    def respond(request):
        assert request.method == "GET" and str(request.url) == ORIGIN + "/api"
        assert request.headers["user-agent"] and "authorization" not in request.headers
        return httpx.Response(200, json=[{"legal": "metadata"}, item, item | {"id": 42}])

    with client(respond) as http:
        batch = read_remoteok(http)
    assert (batch.received, batch.invalid, batch.duplicates) == (2, 0, 1)
    assert len(batch.attempts) == 1 and not batch.replace_feed and not batch.warnings
    (row,) = batch.observations
    assert row.source_key == "42" and row.job_status == "UNKNOWN"
    assert row.job_title == "Python Developer" and row.company_name == "Example"
    assert row.published_at == NOW - timedelta(hours=1)
    assert row.collected_at == NOW and row.valid_until == row.retain_until == NOW + timedelta(
        hours=8
    )
    assert row.job_market == ("INTERNATIONAL",) and row.job_location == "Worldwide"
    assert row.work_format == "REMOTE" and row.job_description is None
    assert row.application_url == row.source_url == url and row.attribution_url == ORIGIN
    assert valid_listing("ROK", url, ORIGIN)
    assert not valid_listing("ROK", url, "https://example.org")
    assert "external.example.org" not in row.model_dump_json()


@pytest.mark.parametrize(
    "place,markets",
    [
        ("🌎 Worldwide", ("INTERNATIONAL",)),
        ("Russia", ("RU",)),
        ("🇺🇸 United States", ("INTERNATIONAL",)),
        ("🇷🇺 Russia", ("RU",)),
        ("🇷🇺 United States", ()),
        ("🇺🇸", ()),
        ("Germany", ("INTERNATIONAL",)),
        ("RU", ("RU",)),
        (None, ()),
        ("Remote", ()),
        ("Worldwide except Russia", ()),
    ],
)
def test_only_explicit_locations_and_epoch(place, markets):
    item = JOB | {"date": None, "epoch": int(NOW.timestamp()), "location": place}
    with client(lambda _: httpx.Response(200, json=[item])) as http:
        (row,) = read_remoteok(http).observations
    assert row.published_at == NOW and row.job_market == markets


def test_invalid_entries_do_not_poison_good_rows_or_invent_dates():
    bad_urls = [
        URL + "?x",
        URL + "/apply",
        URL.replace("remoteok.com", "remoteok.com.example"),
        URL.replace("remoteok.com", "remoteo\N{KELVIN SIGN}.com"),
        URL.replace("https", "HTTPS"),
        URL.replace("python", "Python"),
    ]
    assert not any(valid_listing("ROK", url, ORIGIN) for url in bad_urls)
    bad = [
        *[JOB | {"url": url} for url in bad_urls],
        JOB | {"id": 43},
        JOB | {"position": " "},
        JOB | {"company": ["invalid"]},
        JOB | {"date": "2026-12-27T00:00:00"},
        JOB | {"date": "2026-12-28T00:00:00Z"},
        JOB | {"date": None, "epoch": True},
        None,
    ]
    with client(lambda _: httpx.Response(200, json=[*bad, JOB | {"date": None}])) as http:
        batch = read_remoteok(http)
    (row,) = batch.observations
    assert row.published_at is None and batch.invalid == len(bad)
    assert batch.received == len(bad) + 1 and batch.duplicates == 0
    assert "INVALID_CARD" in batch.warnings


@pytest.mark.parametrize("raw", [b"{", b"{}", b"[]", b'[{"legal":"notice"}]', b'[{"id":42}]'])
def test_malformed_feed_fails_closed(raw):
    with (
        client(
            lambda _: httpx.Response(200, content=raw, headers={"Content-Type": "application/json"})
        ) as http,
        pytest.raises(Fault, match="REMOTEOK_FORMAT"),
    ):
        read_remoteok(http)


def test_no_request_without_access_or_budget_and_recheck_after_fetch():
    with client(lambda _: pytest.fail(), policy=Policy()) as http:
        with pytest.raises(Fault, match="POLICY_BLOCKED"):
            read_remoteok(http)
        assert not http.attempts
    with client(lambda _: pytest.fail(), reserve=lambda _: False) as http:
        with pytest.raises(Fault, match="BUDGET_EXHAUSTED"):
            read_remoteok(http)
        assert not http.attempts

    def check_access():
        if http.attempts:
            raise Fault("ACCESS_EXPIRED")

    with client(lambda _: httpx.Response(200, json=[JOB])) as http:
        with pytest.raises(Fault, match="ACCESS_EXPIRED"):
            read_remoteok(http, check_access=check_access)
        assert len(http.attempts) == 1

"""Synthetic board responses. Never contact employers or follow returned links."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from search_engine.domain.freshness import observation_status
from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers import Registry
from search_engine.providers.career_boards import read_boards
from search_engine.providers.local_jobs import valid_link, valid_listing
from search_engine.stand.sources import CareerAccess
from search_engine.transport.http import Fault, Http, Reply

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACCESS = CareerAccess(boards={"Test-1": "Employer"})
API = {
    "P16": "https://boards-api.greenhouse.io/v1/boards/Test-1/jobs",
    "P17": "https://api.lever.co/v0/postings/Test-1?mode=json&skip=0&limit=100",
    "P18": "https://api.ashbyhq.com/posting-api/job-board/Test-1",
}
ID = "00000000-0000-4000-8000-000000000042"
GREENHOUSE = {
    "id": 42,
    "title": "QA Engineer",
    "absolute_url": "https://job-boards.greenhouse.io/Test-1/jobs/42?gh_jid=42",
    "location": {"name": "Warsaw, Poland"},
    "updated_at": "2026-01-01T01:00:00+01:00",
}
LEVER = {
    "id": ID,
    "text": "Software Engineer",
    "hostedUrl": f"https://jobs.lever.co/Test-1/{ID}",
    "categories": {"location": "Warsaw"},
    "country": "pl",
    "workplaceType": "on-site",
    "createdAt": 1767225600000,
}
ASHBY = {
    "title": "Test Engineer",
    "jobUrl": f"https://jobs.ashbyhq.com/Test-1/{ID}",
    "isListed": True,
    "location": "Moscow",
    "address": {"postalAddress": {"addressCountry": "RU"}},
    "workplaceType": "Hybrid",
    "publishedAt": "2026-01-01T00:00:00Z",
}


def client(provider, respond, reserve=lambda _: True):
    route = Route(provider_id=provider, channel="REST", policy_revision="fixture")
    return Http(
        "owner",
        route,
        Policy.synthetic("owner", [route], NOW),
        lambda: NOW,
        reserve,
        transport=httpx.MockTransport(respond),
    )


@pytest.mark.parametrize("provider", API)
def test_pilot_only_and_exact_transport_scope(provider):
    with client(provider, lambda _: pytest.fail("Unexpected GET")) as http:
        assert provider not in {row["provider_id"] for row in Registry().describe()}
        with pytest.raises(ValueError):
            Registry.authorized(http.route)
        with pytest.raises(ValueError):
            Registry.local_pilot(http.route.model_copy(update={"channel": "HTML"}))
        (manifest,) = Registry.local_pilot(http.route).describe()
        assert manifest["readiness"] == "REQUIRES_MANUAL_CONFIGURATION"
        assert not manifest["production_enabled"]
        (endpoint,) = manifest["endpoints"]
        assert endpoint["pilot"] and endpoint["capability"] == "FEED"
        url = API[provider]
        for target in [url.replace("https:", "http:"), url + "?q=secret", url + "/more"]:
            with pytest.raises(Fault, match="HOST_BLOCKED|INVALID_URL"):
                http.get(target)
        with pytest.raises(Fault, match="INVALID_URL"):
            http.get(url, token="private")
        http.policy.revoke("owner", http.route, "store")
        with pytest.raises(Fault, match="POLICY_BLOCKED"):
            read_boards(http, ACCESS, check_access=lambda: None)
        assert not http.attempts


@pytest.mark.parametrize(
    "provider,body,location,work,market",
    [
        ("P16", {"jobs": [GREENHOUSE]}, "Warsaw, Poland", None, ()),
        ("P17", [LEVER], "Warsaw", "ONSITE", ("INTERNATIONAL",)),
        ("P18", {"jobs": [ASHBY]}, "Moscow", "HYBRID", ("RU",)),
    ],
)
def test_mapping(provider, body, location, work, market):
    def respond(request):
        assert str(request.url) == API[provider]
        assert request.method == "GET" and "authorization" not in request.headers
        return httpx.Response(200, json=body)

    with client(provider, respond) as http:
        batch = read_boards(http, ACCESS, check_access=lambda: None)
    assert batch.received == batch.pages == len(batch.attempts) == 1
    assert not batch.warnings
    (row,) = batch.observations
    assert row.source_key == "Test-1:" + ("42" if provider == "P16" else ID)
    assert row.company_name == "Employer"
    assert (row.job_location, row.work_format, row.job_market) == (location, work, market)
    assert row.job_status == "UNKNOWN"
    assert row.published_at == (None if provider == "P16" else NOW)
    assert row.updated_at == (NOW if provider == "P16" else None)
    deadline = NOW + timedelta(hours=4 if provider == "P18" else 8)
    assert row.valid_until == row.retain_until == deadline
    assert observation_status(row, deadline - timedelta(microseconds=1)) == "FRESH"
    assert observation_status(row, deadline) == "STALE"
    assert row.source_url == row.application_url
    assert valid_link(provider, row.source_url)
    assert valid_listing(provider, row.source_url, row.attribution_url)
    assert not valid_listing(provider, row.source_url, row.attribution_url.lower())
    for url in (row.source_url + "#", row.source_url.replace("https://", "https://evil@")):
        assert not valid_link(provider, url)


def test_only_explicitly_listed_jobs_and_no_market_for_remote():
    visible = ASHBY | {"workplaceType": "Remote", "isRemote": True, "publishedAt": "2026-01-01"}
    hidden = ASHBY | {"isListed": False, "jobUrl": ASHBY["jobUrl"].replace("42", "43")}
    body = {"jobs": [visible, ASHBY | {"isListed": 1}, hidden]}
    with client("P18", lambda _: httpx.Response(200, json=body)) as http:
        batch = read_boards(http, ACCESS, check_access=lambda: None)
    (row,) = batch.observations
    assert row.work_format == "REMOTE" and not row.job_market and row.published_at is None
    assert batch.invalid == 1 and batch.warnings == ("INVALID_CARD",)


def test_board_retention_ends_with_policy_and_expired_policy_blocks_get():
    with client("P18", lambda _: httpx.Response(200, json={"jobs": [ASHBY]})) as http:
        deadline = http.authorize()
        http.clock = lambda: deadline - timedelta(minutes=20)
        (row,) = read_boards(http, ACCESS, check_access=lambda: None).observations
        assert row.valid_until == row.retain_until == deadline
        http.clock = lambda: deadline
        with pytest.raises(Fault, match="POLICY_BLOCKED"):
            read_boards(http, ACCESS, check_access=lambda: None)
        assert len(http.attempts) == 1


@pytest.mark.parametrize("hidden_first", [True, False])
@pytest.mark.parametrize("identity", [{"jobUrl": ASHBY["jobUrl"]}, {"id": ID}])
def test_ashby_hidden_uuid_wins_in_both_orders_on_its_own_board(hidden_first, identity):
    hidden = {"isListed": False, **identity}
    jobs = [hidden, ASHBY] if hidden_first else [ASHBY, hidden]
    other = ASHBY | {"jobUrl": ASHBY["jobUrl"].replace("42", "43")}
    foreign = {"isListed": False, "jobUrl": other["jobUrl"].replace("Test-1", "other")}
    body = {"jobs": [*jobs, other, foreign]}
    with client("P18", lambda _: httpx.Response(200, json=body)) as http:
        batch = read_boards(http, ACCESS, check_access=lambda: None)
    assert [row.source_url for row in batch.observations] == [other["jobUrl"]]
    assert batch.received == 1 and not batch.warnings


@pytest.mark.parametrize(
    "workplace,country,work,market",
    [
        ("Hybrid", "United States", "HYBRID", ("INTERNATIONAL",)),
        ("Hybrid", "Russian Federation", "HYBRID", ("RU",)),
        ("Hybrid", "Other", "HYBRID", ()),
        (None, "United States", None, ()),
    ],
)
def test_ashby_is_remote_alone_does_not_distinguish_hybrid(workplace, country, work, market):
    job = ASHBY | {
        "workplaceType": workplace,
        "isRemote": True,
        "address": {"postalAddress": {"addressCountry": country}},
    }
    body = {"jobs": [job, ASHBY | {"id": [ID]}, ASHBY | {"id": 42}]}
    with client("P18", lambda _: httpx.Response(200, json=body)) as http:
        batch = read_boards(http, ACCESS, check_access=lambda: None)
    (row,) = batch.observations
    assert (row.work_format, row.job_market) == (work, market)
    assert batch.invalid == 2


def test_greenhouse_links_must_match_board_and_job():
    link = "https://boards.greenhouse.io/Test-1/jobs/42"
    links = [link, link + "?gh_jid=1", link + "?token=abc", link + "3", link.replace("Test", "x")]
    body = {"jobs": [GREENHOUSE | {"absolute_url": url} for url in links]}
    with client("P16", lambda _: httpx.Response(200, json=body)) as http:
        batch = read_boards(http, ACCESS, check_access=lambda: None)
    assert batch.invalid == 4 and batch.observations[0].source_url == link
    assert not valid_link("P16", links[1])


def test_lever_three_pages_bounded_no_retries_or_credentials():
    steps = []

    def respond(request):
        steps.append(str(request.url))
        return httpx.Response(
            200, json=[LEVER | {"createdAt": None, "workplaceType": "remote"}] * 100
        )

    with client("P17", respond) as http:
        batch = read_boards(http, ACCESS, check_access=lambda: steps.append("check"))
    assert steps == [
        step
        for skip in (0, 100, 200)
        for step in ("check", API["P17"].replace("skip=0", f"skip={skip}"), "check")
    ] + ["check"]
    assert batch.truncated and batch.pages == 3 and batch.warnings == ("BOARD_PAGE_LIMIT",)
    assert batch.received == 300 and batch.duplicates == 299
    (row,) = batch.observations
    assert row.published_at is None and not row.job_market


MULTI = ACCESS.model_copy(update={"boards": {"Test-1": "Employer", "two": "Two", "three": "Three"}})


@pytest.mark.parametrize(
    "error", [httpx.Response(404), httpx.Response(302), httpx.Response(200, json={})]
)
def test_local_failure_preserves_other_employers_and_namespaces_ids(error):
    def respond(request):
        slug = request.url.path.split("/")[-2]
        if slug == "two":
            return error
        link = GREENHOUSE["absolute_url"].replace("Test-1", slug)
        return httpx.Response(200, json={"jobs": [GREENHOUSE | {"absolute_url": link}]})

    with client("P16", respond) as http:
        batch = read_boards(http, MULTI, check_access=lambda: None)
    assert [r.source_key for r in batch.observations] == ["Test-1:42", "three:42"]
    assert batch.warnings == ("BOARD_SKIPPED_2",) and len(batch.attempts) == 3


@pytest.mark.parametrize(
    "status,code", [(429, "RATE_LIMITED"), (401, "ACCESS_DENIED"), (403, "ACCESS_DENIED")]
)
def test_approval_or_rate_failure_stops_batch(status, code):
    responses = iter([httpx.Response(200, json=[LEVER]), httpx.Response(status)])
    with client("P17", lambda _: next(responses)) as http:
        with pytest.raises(Fault, match=code):
            read_boards(http, MULTI, check_access=lambda: None)
        assert len(http.attempts) == 2


@pytest.mark.parametrize(
    "status,delay,code",
    [
        (401, None, "ACCESS_DENIED"),
        (403, None, "ACCESS_DENIED"),
        (429, 108000, "RATE_LIMITED"),
        (503, 108000, "UNAVAILABLE"),
        (404, None, "RESTART_REQUIRED"),
    ],
)
def test_profile_change_during_failed_get_preserves_denial_or_backoff(status, delay, code):
    def check():
        if http.attempts:
            raise Fault("RESTART_REQUIRED")

    headers = {"Retry-After": str(delay)} if delay is not None else {}
    with client("P17", lambda _: httpx.Response(status, headers=headers)) as http:
        with pytest.raises(Fault, match=code) as error:
            read_boards(http, MULTI, check_access=check)
        assert error.value.retry_after == delay
        assert len(http.attempts) == 1


@pytest.mark.parametrize(
    "provider,status,delay,code",
    [
        ("P16", 403, None, "ACCESS_DENIED"),
        ("P17", 401, None, "ACCESS_DENIED"),
        ("P18", 429, 108000, "RATE_LIMITED"),
        ("P16", 503, 108000, "UNAVAILABLE"),
        ("P17", 200, None, "POLICY_BLOCKED"),
    ],
)
def test_session_expiry_preserves_board_errors_without_reading_body(provider, status, delay, code):
    class Unreadable(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Expired session must never read the response body")

    def respond(_):
        http.clock = lambda: deadline + timedelta(seconds=1)
        headers = {"Content-Type": "application/json"}
        if delay is not None:
            headers["Retry-After"] = str(delay)
        return httpx.Response(status, headers=headers, stream=Unreadable())

    with client(provider, respond) as http:
        deadline = http.authorize()
        http.clock = lambda: deadline - timedelta(seconds=1)
        with pytest.raises(Fault, match=code) as error:
            read_boards(http, MULTI, check_access=lambda: None)
        assert error.value.retry_after == delay
        assert len(http.attempts) == 1


def test_quota_and_config_change_stop_after_first_request():
    def respond(_):
        return httpx.Response(200, json=[LEVER] * 100)

    charges = iter([True, False])
    with client("P17", respond, reserve=lambda _: next(charges)) as http:
        with pytest.raises(Fault, match="BUDGET_EXHAUSTED"):
            read_boards(http, MULTI, check_access=lambda: None)
        assert len(http.attempts) == 1

    def check():
        if http.attempts:
            raise Fault("RESTART_REQUIRED")

    with client("P17", respond) as http:
        with pytest.raises(Fault, match="RESTART_REQUIRED"):
            read_boards(http, MULTI, check_access=check)
        assert len(http.attempts) == 1


def test_json_shapes_are_not_interchangeable():
    with pytest.raises(Fault, match="INVALID_JSON"):
        Reply(200, b"[]").json()
    with pytest.raises(Fault, match="INVALID_JSON"):
        Reply(200, b"{}").json_array()


@pytest.mark.parametrize("body", [[LEVER] * 101, [LEVER | {"id": "wrong"}], [None]])
def test_malformed_responses_do_not_publish_empty_success(body):
    with (
        client("P17", lambda _: httpx.Response(200, json=body)) as http,
        pytest.raises(Fault, match="SCHEMA_ERROR"),
    ):
        read_boards(http, ACCESS, check_access=lambda: None)

"""Synthetic wire objects modeled on the documented P12 REST envelope."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.providers.himalayas import Himalayas
from search_engine.transport.http import Fault, Http

NOW = datetime(2026, 12, 26, tzinfo=UTC)
ROUTE = Route(provider_id="P12", channel="REST", policy_revision="fixture")
GUID = "https://himalayas.app/companies/sample/jobs/backend"


def card(guid=GUID, **changes):
    return {
        "guid": guid,
        "applicationLink": guid + "?utm_source=api",
        "title": "Backend Engineer",
        "companyName": "Example",
        "locationRestrictions": [],
        "timezoneRestrictions": [5.5],
        "pubDate": NOW.timestamp() - 600,
        "expiryDate": NOW.timestamp() + 3600,
        "description": "<div>discarded</div>",
        **changes,
    }


def transport(replies, calls):
    def mock(request):
        assert request.url.host == "himalayas.app" and request.method == "GET"
        calls.append(request)
        response = replies.pop(0)
        if isinstance(response, int):
            return httpx.Response(response)
        return httpx.Response(200, json=response)

    return Http(
        "fixture",
        ROUTE,
        Policy.synthetic("fixture", [ROUTE], NOW),
        lambda: NOW,
        lambda _: True,
        transport=httpx.MockTransport(mock),
    )


def test_short_pages_group_duplicates_latest_info_and_preserve_attribution():
    calls = []
    pages = [
        {"jobs": [card()], "totalCount": 1},
        {"jobs": [card()]},
        {"jobs": []},
        {"jobs": [card()]},
        {"jobs": []},
        {"job": card(title="Current title")},
    ]
    with transport(pages, calls) as http:
        batch = Himalayas(http, token="fixture").search(("c++", "qa", "qa"))
    assert [(r.url.params["q"], r.url.params["page"]) for r in calls[:-1]] == [
        ("c++", "1"),
        ("c++", "2"),
        ("c++", "3"),
        ("qa", "1"),
        ("qa", "2"),
    ]
    assert all(req.headers["authorization"] == "Bearer fixture" for req in calls)
    assert all(set(req.url.params) == {"q", "sort", "page"} for req in calls[:-1])
    assert calls[-1].url.path == "/jobs/api/companies/sample/jobs/backend"
    assert not pages and not batch.truncated and not batch.warnings
    assert batch.received == 3 and batch.duplicates == 2 and batch.pages == 5
    assert len(set(batch.attempts)) == 6
    (item,) = batch.observations
    assert item.application_url == GUID + "?utm_source=api"
    assert item.attribution_url == "https://himalayas.app" and item.source_url == GUID
    assert item.source_key == GUID and item.job_title == "Current title"
    assert item.updated_at == NOW - timedelta(minutes=10) and item.published_at is None
    assert item.job_description is None and item.valid_until == NOW + timedelta(minutes=15)
    assert item.job_market == ("INTERNATIONAL",)
    assert "Current title" not in repr(batch)


def test_browse_obeys_cursor_and_shares_guid_with_search():
    pages = [
        {"jobs": [], "nextCursor": "x+/="},
        {"jobs": [card()]},
        {"jobs": [card()]},
        {"jobs": []},
    ]
    calls = []
    with transport(pages, calls) as http:
        client = Himalayas(http, verify_status=False)
        browse = client.browse()
        search = client.search(("backend",))
    assert not pages and calls[1].url.params["cursor"] == "x+/="
    assert "authorization" not in calls[0].headers
    assert browse.pages == 2 and not browse.truncated
    assert browse.observations[0].source_key == search.observations[0].source_key == GUID
    assert browse.observations[0].valid_until is None
    assert set(browse.attempts).isdisjoint(search.attempts)


def test_status_closed_expired_and_missing():
    expired = card(GUID + "-expired", expiryDate=NOW.timestamp())
    with transport([{"jobs": [card(), card(GUID + "-missing"), expired]}, 410, 404], []) as http:
        batch = Himalayas(http, max_pages=1).search(("backend",))
    assert batch.truncated and set(batch.warnings) == {"STATUS_NOT_FOUND", "PAGE_LIMIT"}
    closed, missing, old = batch.observations
    assert old.job_status == closed.job_status == "CLOSED" and closed.application_url is None
    assert old.company_name is None and old.job_title == "[CLOSED]"
    assert missing.job_status == "UNKNOWN" and missing.valid_until is None
    assert len(batch.attempts) == 3


def test_location_restrictions_are_not_hiring_country():
    omitted = card(GUID + "-missing")
    del omitted["locationRestrictions"]
    jobs = [
        omitted,
        card(GUID + "-local", locationRestrictions=[" Russia ", "India", "Russia"]),
        card(),
    ]
    with transport([{"jobs": jobs}], []) as http:
        batch = Himalayas(http, verify_status=False).browse()
    assert [o.job_market for o in batch.observations] == [(), (), ("INTERNATIONAL",)]
    assert [o.eligible_scope for o in batch.observations] == [None, "LIST", "WORLDWIDE"]
    assert [o.location_requirements for o in batch.observations] == [None, ("Russia", "India"), ()]


@pytest.mark.parametrize(
    ("search", "detail", "expected"),
    [([], ["India"], ("India",)), (["India"], [], ()), (["India"], None, ("India",))],
)
def test_verified_locations_take_precedence_without_losing_known_restrictions(
    search, detail, expected
):
    current = card(locationRestrictions=detail)
    if detail is None:
        del current["locationRestrictions"]
    replies = [{"jobs": [card(locationRestrictions=search)]}, {"job": current}]
    with transport(replies, []) as http:
        (row,) = Himalayas(http).browse().observations
    assert row.location_requirements == expected
    assert row.job_market == (() if expected else ("INTERNATIONAL",))


def test_reject_unrecognized_types_and_never_fetch_wrong_application_links():
    invalid = [
        card(applicationLink=GUID),
        card(applicationLink="https://other.invalid/page?utm_source=api"),
        card(locationRestrictions=[{"name": "Brazil"}]),
        card(locationRestrictions=[" "]),
        card(locationRestrictions=["India\x00"]),
        card(timezoneRestrictions=["UTC"]),
        card(locationRestrictions=None),
        card(expiryDate=True),
        card(title="---"),
        None,
    ]
    calls = []
    with transport([{"jobs": invalid}], calls) as http:
        batch = Himalayas(http).browse()
    assert not batch.observations and batch.invalid == len(invalid)
    assert "INVALID_CARD" in batch.warnings and len(calls) == 1


def test_cursor_loop_and_malformed_responses_stop_without_a_partial_commit():
    page = {"jobs": [], "nextCursor": "x"}
    with transport([page, page], []) as http, pytest.raises(Fault, match="CURSOR_CYCLE"):
        Himalayas(http).browse()
    with transport([{}], []) as http, pytest.raises(Fault, match="SCHEMA_ERROR"):
        Himalayas(http).search(("term",))
    with (
        transport([{"job": card(GUID + "-different")}], []) as http,
        pytest.raises(Fault, match="SCHEMA_ERROR"),
    ):
        Himalayas(http).status(GUID)
    with transport([], []) as http, pytest.raises(Fault, match="INVALID_GUID"):
        Himalayas(http).status("https://wrong.invalid")


@pytest.mark.parametrize(
    ("wire", "status"), [({"job": card()}, "OPEN"), (410, "CLOSED"), (404, "UNKNOWN")]
)
def test_standalone_status(wire, status):
    with transport([wire], []) as http:
        assert Himalayas(http).status(GUID) == status

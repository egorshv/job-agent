"""Exercise the same owner UI, queue, client and DB as compose, with a mock origin only."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from search_engine.stand import create_app
from search_engine.stand.runtime import CASES, SOURCES, demo_service, live_service

pytestmark = pytest.mark.postgres
REQUEST = {
    "market": "INTERNATIONAL",
    "title_keywords": ["Engineer"],
    "exclude_keywords": ["Intern"],
    "sources": ["P12"],
    "public_read": True,
}


@contextmanager
def ui(mode, service):
    @contextmanager
    def runtime():
        yield {mode: service}, []

    with TestClient(
        create_app(runtime), base_url="http://localhost", headers={"X-Search-Stand": "1"}
    ) as client:
        yield client


def run(client, service, mode, query):
    path = f"/api/{mode}/runs"
    accepted = client.post(path, json=query)
    assert accepted.status_code == 202
    path += "/" + accepted.json()["id"]
    assert client.get(path).json()["status"] == "QUEUED"
    assert service.work_once()
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return path, response.json()


def card(slug, title="Backend Engineer", **changes):
    url = "https://himalayas.app/companies/example/jobs/" + slug
    at = datetime.now(UTC)
    return {
        "guid": url,
        "title": title,
        "companyName": "Example",
        "locationRestrictions": [],
        "pubDate": int(at.timestamp()),
        "expiryDate": int((at + timedelta(hours=2)).timestamp()),
        "applicationLink": url + "?utm_source=api",
        "description": "not-for-export",
        **changes,
    }


def test_stand_demo_presets_and_isolation(engine):
    service = demo_service(engine)
    with ui("demo", service) as client:
        assert client.get("/").status_code == 200
        for case in CASES["runs"]:
            query = case["request"] | {"sources": list(SOURCES)}
            _, data = run(client, service, "demo", query)
            assert data["stats"]["attempts"] == 0
            assert data["status"] == "COMPLETED"
            assert len(data["items"]) == len(case["jobs"])
            assert all("url" not in row for row in data["items"])
        query = CASES["runs"][0]["request"] | {"sources": ["P14"]}
        _, data = run(client, service, "demo", query)
        assert data["stats"]["duplicates"] == 0
        assert data["items"][0]["sources"] == ["P14"]
        assert client.post("/api/demo/runs", json=REQUEST).status_code == 422


def test_demo_all_markets_and_periods_apply_to_worker_and_cards(engine):
    service = demo_service(engine)
    query = {"market": "ALL", "title_keywords": ["Engineer", "лидер"], "sources": list(SOURCES)}
    with ui("demo", service) as client:
        _, full = run(client, service, "demo", query)
        assert any(not card["markets"] for card in full["items"])
        assert full["stats"]["reasons"]["MARKET_UNKNOWN"] == 0
        counts = []
        for hours in (24, 48, 168):
            _, result = run(client, service, "demo", query | {"published_within_hours": hours})
            stats = result["stats"]
            cutoff = datetime.fromisoformat(stats["as_of"]) - timedelta(hours=hours)
            assert stats["unique"] == len(result["items"])
            assert stats["snapshot"] == sum(stats["reasons"].values())
            assert stats["reasons"]["OUTSIDE_PERIOD"] > 0
            assert all(datetime.fromisoformat(i["date"]) > cutoff for i in result["items"])
            counts.append(stats["unique"])
        assert 0 < counts[0] < counts[1] < counts[2] < full["stats"]["unique"]


def test_stand_confirmed_jobs_cache_and_expiry(engine):
    calls = []
    listing = card("backend")
    other = [
        card("closed"),
        card("missing"),
        card("junior", "Intern Engineer"),
        card("restricted", locationRestrictions=["Ireland"]),
    ]

    def respond(req):
        calls.append(req)
        assert req.url.host == "himalayas.app" and "authorization" not in req.headers
        if req.url.path.endswith("/search"):
            assert dict(req.url.params) == {
                "worldwide": "true",
                "page": "1",
                "q": "engineer",
                "sort": "recent",
            }
            return httpx.Response(200, json={"jobs": [listing, listing, *other]})
        slug = req.url.path.split("/")[-1]
        if slug in ("closed", "missing"):
            return httpx.Response(410 if slug == "closed" else 404)
        return httpx.Response(
            200, json={"job": next(c for c in [listing, *other] if c["guid"].endswith("/" + slug))}
        )

    service = live_service(engine, transport=httpx.MockTransport(respond))
    with ui("live", service) as client:
        path, data = run(client, service, "live", REQUEST)
        assert data["stats"]["received"] == data["stats"]["attempts"] == len(calls) == 6
        assert data["stats"]["verified_now"] == data["stats"]["unique"] == 1
        assert data["stats"]["reasons"]["EXCLUDED"] == 1
        assert data["stats"]["reasons"]["LOCATION_RESTRICTED"] == 1
        assert data["location_restricted_items"][0]["location_requirements"] == ["Ireland"]
        assert "not-for-export" not in str(data)
        (row,) = data["items"]
        assert row["status"] == "OPEN" and row["url"] == listing["applicationLink"]
        assert row["attribution"] == "https://himalayas.app"
        _, cached = run(client, service, "live", REQUEST)
        assert cached["stats"]["attempts"] == cached["stats"]["verified_now"] == 0
        assert len(calls) == 6 and cached["items"] == data["items"]
        service.clock = lambda: datetime.now(UTC) + timedelta(minutes=16)
        assert client.get(path).status_code == 410


def test_all_markets_separates_only_fresh_matching_location_restrictions(engine):
    unknown = card("unknown")
    del unknown["locationRestrictions"]
    india = {"locationRestrictions": ["India"]}
    at = datetime.now(UTC)
    jobs = [
        card("world", timezoneRestrictions=[5.5]),
        unknown,
        card("india", **india),
        card(
            "multiple",
            locationRestrictions=["Canada", "Mexico"],
            pubDate=(at - timedelta(hours=1)).timestamp(),
        ),
        card("old", pubDate=(at - timedelta(days=2)).timestamp(), **india),
        card("excluded", "Intern Engineer", **india),
        card("unrelated", "Designer", **india),
        card("closed", **india),
    ]

    def respond(req):
        if req.url.path.endswith("/search"):
            assert "worldwide" not in req.url.params
            return httpx.Response(200, json={"jobs": jobs})
        if req.url.path.endswith("/closed"):
            return httpx.Response(410)
        slug = req.url.path.split("/")[-1]
        current = next(j for j in jobs if j["guid"].endswith("/" + slug))
        return httpx.Response(200, json={"job": current})

    service = live_service(engine, transport=httpx.MockTransport(respond))
    query = REQUEST | {"market": "ALL", "published_within_hours": 24}
    with ui("live", service) as client:
        _, data = run(client, service, "live", query)
        stats = data["stats"]
        assert stats["MATCH"] == stats["unique"] == stats["verified_now"] == 2
        assert stats["snapshot"] == sum(stats["reasons"].values()) == len(jobs)
        assert stats["reasons"]["LOCATION_RESTRICTED"] == 2
        assert {i["url"]: i["location_requirements"] for i in data["items"]} == {
            jobs[0]["applicationLink"]: [],
            unknown["applicationLink"]: None,
        }
        restricted = data["location_restricted_items"]
        assert [i["location_requirements"] for i in restricted] == [["India"], ["Canada", "Mexico"]]
        assert all(i["matched"] == ["engineer"] and i["markets"] == [] for i in restricted)
        _, cached = run(client, service, "live", query)
        assert cached["stats"]["attempts"] == 0
        assert cached["location_restricted_items"] == restricted


def test_restricted_only_results_expire_like_main_cards(engine):
    job = card("india", locationRestrictions=["India"])

    def respond(req):
        data = {"jobs": [job]} if req.url.path.endswith("/search") else {"job": job}
        return httpx.Response(200, json=data)

    service = live_service(engine, transport=httpx.MockTransport(respond))
    with ui("live", service) as client:
        path, data = run(client, service, "live", REQUEST | {"market": "ALL"})
        assert data["items"] == []
        assert data["stats"]["unique"] == data["stats"]["MATCH"] == 0
        assert data["location_restricted_items"][0]["url"] == job["applicationLink"]
        service.clock = lambda: datetime.now(UTC) + timedelta(minutes=16)
        assert client.get(path).status_code == 410


def test_live_search_matches_the_tenth_phrase(engine):
    terms = [f"role{i}" for i in range(9)] + ["backend engineer"]
    listing = card("backend")
    searched = []

    def respond(req):
        if req.url.path.endswith("/search"):
            phrase = req.url.params["q"]
            searched.append(phrase)
            jobs = [listing] if phrase == "backend engineer" else []
            return httpx.Response(200, json={"jobs": jobs})
        return httpx.Response(200, json={"job": listing})

    service = live_service(engine, transport=httpx.MockTransport(respond))
    with ui("live", service) as client:
        _, data = run(client, service, "live", REQUEST | {"title_keywords": terms})
        assert sorted(searched) == sorted(terms)
        (row,) = data["items"]
        assert row["matched"] == ["backend engineer"]


def test_public_route_requires_deliberate_local_post(engine):
    service = live_service(
        engine, transport=httpx.MockTransport(lambda req: pytest.fail("network"))
    )
    with ui("live", service) as client:
        path = "/api/live/runs"
        too_many = REQUEST | {"title_keywords": [f"role{i}" for i in range(11)]}
        rejected = client.post(path, json=too_many)
        assert rejected.status_code == 422
        assert rejected.json()["code"] == "TOO_MANY_TERMS"
        for change in (
            {"public_read": False},
            {"market": "RU"},
            {"sources": ["P03"]},
            {"sources": []},
            {"sources": ["P12", "P12"]},
            {"sources": ["P12", "TG"]},
            {"published_within_hours": "24"},
            {"published_within_hours": 72},
            {"market": "WORLD"},
            {"url": "other"},
            {"exclude_keywords": ["engineer"]},
        ):
            assert client.post(path, json=REQUEST | change).status_code == 422
        assert (
            client.post(path, json=REQUEST, headers={"Origin": "https://example.org"}).status_code
            == 403
        )
        assert client.post(path, json=REQUEST, headers={"Host": "example.org"}).status_code == 400
        client.headers.pop("X-Search-Stand")
        assert client.post(path, json=REQUEST).status_code == 403
        assert not service.work_once()


def test_live_origin_failure_never_becomes_demo(engine):
    def offline(req):
        raise httpx.ConnectError("private diagnostic")

    service = live_service(engine, transport=httpx.MockTransport(offline))
    with ui("live", service) as client:
        _, data = run(client, service, "live", REQUEST)
        assert data["status"] == "FAILED" and "NETWORK_ERROR" in data["warnings"]
        assert data["stats"]["attempts"] == 1 and "items" not in data
        assert "private diagnostic" not in str(data)


def test_interactive_call_limit_prioritizes_titles(engine):
    cards = (
        [card(str(i), "Designer") for i in range(7)]
        + [card(str(i), locationRestrictions=["India"]) for i in range(7, 19)]
        + [card("19")]
    )

    def respond(req):
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"jobs": cards})
        return httpx.Response(200, json={"job": cards[int(req.url.path.split("/")[-1])]})

    service = live_service(engine, transport=httpx.MockTransport(respond))
    with ui("live", service) as client:
        _, data = run(client, service, "live", REQUEST)
        assert data["stats"]["attempts"] == 13 and data["stats"]["received"] == 20
        assert data["stats"]["verified_now"] == 1
        assert len(data["location_restricted_items"]) == 11
        assert "STATUS_LIMIT" in data["warnings"]


def test_unrelated_cached_vacancies_cannot_mask_a_failed_search(engine):
    def respond(req):
        if req.url.params.get("q") == "designer":
            raise httpx.ConnectError("offline")
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"jobs": [card("test")]})
        return httpx.Response(200, json={"job": card("test")})

    service = live_service(engine, transport=httpx.MockTransport(respond))
    with ui("live", service) as client:
        _, valid = run(client, service, "live", REQUEST)
        assert len(valid["items"]) == 1
        _, failed = run(client, service, "live", REQUEST | {"title_keywords": ["Designer"]})
        assert failed["status"] == "FAILED" and "NETWORK_ERROR" in failed["warnings"]
        assert "items" not in failed


def test_invalid_page_never_passes_as_empty_search(engine):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"jobs": [{}]}))
    service = live_service(engine, transport=transport)
    with ui("live", service) as client:
        _, data = run(client, service, "live", REQUEST)
        assert data["status"] == "FAILED" and "SCHEMA_ERROR" in data["warnings"]
        assert "items" not in data

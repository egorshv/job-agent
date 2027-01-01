"""Offline checks for the local P04 catalogue. No access to live listings."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from search_engine.domain.title import match_title
from search_engine.policy import Policy
from search_engine.ports import Query, Route
from search_engine.providers import Registry
from search_engine.providers.geekjob import read_catalog
from search_engine.providers.local_jobs import valid_listing
from search_engine.transport.http import Fault, Http

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
ROUTE = Route(provider_id="P04", channel="HTML", policy_revision="test")
SITE = "https://geekjob.ru"
JOB = "/vacancy/64f0abc01234567890abcdef"
CARD = f'<article class="vacancy"><h2><a href="{JOB}">Python Developer</a></h2></article>'
NEXT = '<link rel="next" href="?page=2">'


def client(respond, *, reserve=lambda _: True, policy=None, route=ROUTE):
    return Http(
        "test",
        route,
        policy or Policy.synthetic("test", [route], NOW),
        lambda: NOW,
        reserve,
        transport=httpx.MockTransport(respond),
        retries=0,
    )


def read(http, max_pages=1, check_access=lambda: None):
    return read_catalog(http, SimpleNamespace(max_pages=max_pages), check_access=check_access)


def parse(html):
    with client(lambda _: httpx.Response(200, html=html)) as http:
        return read(http)


def test_p04_is_only_automated_in_its_own_local_pilot():
    with pytest.raises(ValueError):
        Registry.authorized(ROUTE)
    for registry in (Registry(), Registry.synthetic([ROUTE])):
        rows = registry.describe()
        manifest = next(row for row in rows if row["provider_id"] == "P04")
        assert len(rows) == 15 and manifest["readiness"] == "MANUAL_ONLY"
        assert not manifest["endpoints"]
    registry = Registry.local_pilot(ROUTE)
    (manifest,) = registry.describe()
    (endpoint,) = manifest["endpoints"]
    assert manifest["provider_id"] == "P04" and not manifest["production_enabled"]
    assert endpoint["pilot"] and endpoint["channel"] == "HTML" and endpoint["capability"] == "FEED"
    query = Query(market="RU", title_keywords=("python",))
    for policy in (Policy(), Policy.synthetic("test", [ROUTE], NOW)):
        (plan,) = registry.plan("test", query, "auto", NOW, policy)
        assert not plan.selected


def test_only_unsigned_catalog_pages_can_be_requested():
    with client(lambda _: pytest.fail("unexpected request")) as http:
        for url in [
            SITE + JOB,
            SITE + "/vacancies?page=0",
            SITE + "/vacancies?page=6",
            SITE + "/vacancies?query=python",
            SITE + "/vacancies?page=2&key=x",
            "http://geekjob.ru/vacancies",
            "https://geekjob.ru.example/vacancies",
        ]:
            with pytest.raises(Fault):
                http.get(url)
        with pytest.raises(Fault, match="INVALID_URL"):
            http.get(SITE + "/vacancies", token="test")
        assert not http.attempts


def test_wrong_route_missing_grants_and_exhausted_budget_prevent_reads():
    def unexpected(_):
        pytest.fail("unexpected request")

    wrong = Route(provider_id="P13", channel="HTML", policy_revision="test")
    for options, fault in [
        ({"route": wrong}, "WRONG_ROUTE"),
        ({"policy": Policy()}, "POLICY_BLOCKED"),
        ({"reserve": lambda _: False}, "BUDGET_EXHAUSTED"),
    ]:
        with client(unexpected, **options) as http, pytest.raises(Fault, match=fault):
            read(http)


def test_single_listing_canonical_fields_and_limited_retention():
    html = f"""
        <article class="vacancy">
            <h2><a href="{SITE}{JOB}?utm_campaign=private#more">Python &amp; C++</a></h2>
            <span class="company">Example Co</span>
            <span class="hiring-country">Найм: Россия</span>
            <time itemprop="datePosted" datetime="2026-12-27T14:00:00+03:00"></time>
            <a href="{JOB}">Подробнее</a><p>private description</p>
        </article>"""
    policy = Policy.synthetic("test", [ROUTE], NOW - timedelta(days=365, hours=-2))
    with client(lambda _: httpx.Response(200, html=html), policy=policy) as http:
        batch = read(http)
    (row,) = batch.observations
    assert row.job_title == "Python & C++" and row.company_name == "Example Co"
    assert row.source_key == row.application_url == row.source_url == SITE + JOB
    assert valid_listing("P04", row.application_url, row.attribution_url)
    assert not valid_listing("P04", row.application_url, "https://t.me/geekjobs")
    assert row.job_market == ("RU",) and row.job_status == "UNKNOWN"
    assert row.published_at == NOW - timedelta(hours=1) and row.collected_at == NOW
    assert row.valid_until == row.retain_until == NOW + timedelta(hours=2)
    assert "private" not in row.model_dump_json() and row.job_description is None
    assert not batch.replace_feed and batch.received == 1


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ("<p>Россия, Москва, удалённо</p>", ()),
        (
            '<div itemprop="applicantLocationRequirements"><meta itemprop="addressCountry" content="RU"></div>',
            (),
        ),
        ('<span class="hiring-country">Россия</span>', ("RU",)),
        (
            '<span class="hiring-country"><meta itemprop="addressCountry" content="KZ"></span>',
            ("INTERNATIONAL",),
        ),
        ('<span class="hiring-country">RU</span><span class="hiring-country">US</span>', ()),
        ('<span class="hiring-country">Неизвестно</span>', ()),
    ],
)
def test_only_confirmed_hiring_countries_determine_market(metadata, expected):
    (row,) = parse(f'<a href="{JOB}"><h3>Python Lead</h3>{metadata}</a>').observations
    assert row.job_market == expected
    assert row.valid_until == NOW + timedelta(days=1)


@pytest.mark.parametrize(
    "tag",
    [
        '<time datetime="2026-12-27T10:00:00Z">Сегодня</time>',
        '<meta itemprop="datePosted" content="2026-12-27">',
        '<time itemprop="datePosted" datetime="2026-12-27T12:00:00"></time>',
        '<time itemprop="datePosted" datetime="2026-12-28T12:00:00Z"></time>',
    ],
)
def test_only_explicit_publication_timestamps_with_zone_are_used(tag):
    (row,) = parse(CARD.replace("</article>", tag + "</article>")).observations
    assert row.published_at is None


@pytest.mark.parametrize(
    "url",
    [
        "https://geekjob.ru.example" + JOB,
        "https://geekjob.ru@example.org" + JOB,
        "http://geekjob.ru" + JOB,
        SITE + JOB + "/apply",
        SITE + JOB + "?token=private",
        SITE + JOB + "%2f..",
        SITE + "/vacancies",
        "https://t.me/geekjobs/1",
    ],
)
def test_untrusted_or_private_links_are_neither_published_nor_followed(url):
    assert not valid_listing("P04", url, SITE)
    with pytest.raises(Fault, match="GEEKJOB_FORMAT"):
        parse(CARD.replace(JOB, url))


@pytest.mark.parametrize("total, pages, warnings", [(3, 3, ()), (6, 5, ("GEEKJOB_PAGE_LIMIT",))])
def test_numbered_pagination_reads_only_consecutive_catalog_pages(total, pages, warnings):
    calls = []

    def respond(request):
        calls.append(str(request.url))
        current = len(calls)
        links = "".join(
            f'<li><a href="/vacancies/{n}">{n}</a></li>'
            for n in reversed(range(1, total + 1))
            if n != current
        )
        card = CARD.replace(JOB, f"/vacancy/job-{current}")
        return httpx.Response(200, html=card + f'<ul class="pagination">{links}{links}</ul>')

    with client(respond) as http:
        batch = read(http, 5)
    assert calls == [SITE + "/vacancies"] + [
        SITE + f"/vacancies?page={n}" for n in range(2, pages + 1)
    ]
    assert batch.pages == batch.received == len(batch.observations) == pages
    assert batch.truncated == bool(warnings) and batch.warnings == warnings


def test_vacancy_name_wins_over_other_links_to_the_same_job():
    html = f"""
        <li>
            <a href="{JOB}">Java</a>
            <p class="vacancy-name"><a class="title" href="{JOB}">Python Developer</a></p>
            <a href="{JOB}">Java</a>
        </li>
        <li>
            <a href="/vacancy/other">Python</a>
            <p class="vacancy-name"><a class="title" href="/vacancy/other">Java Lead</a></p>
        </li>"""
    batch = parse(html)
    assert batch.received == 2 and batch.duplicates == 0
    titles = {row.source_key: row.job_title for row in batch.observations}
    assert titles == {SITE + JOB: "Python Developer", SITE + "/vacancy/other": "Java Lead"}
    query = Query(market="ALL", title_keywords=("python",))
    matches = [url for url, title in titles.items() if match_title(query, title).included]
    assert matches == [SITE + JOB]


def test_conflicting_explicit_titles_cannot_be_resolved_by_link_order():
    html = f"""<li><p class="vacancy-name">
        <a class="title" href="{JOB}">Python Developer</a>
        <a class="title" href="{JOB}">Java Lead</a>
    </p></li>"""
    with pytest.raises(Fault, match="GEEKJOB_FORMAT"):
        parse(html)


def test_pages_overlap_stop_at_limit_and_do_not_leak_arguments():
    calls = []

    def respond(request):
        calls.append(str(request.url))
        assert not {"authorization", "cookie"} & request.headers.keys()
        if request.url.query:
            html = CARD + '<a href="/vacancy/another">QA Lead</a><a href="/vacancies?page=3">3</a>'
        else:
            html = CARD + NEXT
        return httpx.Response(200, html=html)

    with client(respond) as http:
        batch = read(http, 2)
    assert calls == [SITE + "/vacancies", SITE + "/vacancies?page=2"]
    assert batch.truncated and batch.warnings == ("GEEKJOB_PAGE_LIMIT",)
    assert batch.received == 3 and batch.duplicates == 1 and len(batch.observations) == 2
    assert len(batch.attempts) == batch.pages == 2
    assert json.loads(batch.cursor) == {"pages": [1, 2], "max_pages": 2, "more": True}


@pytest.mark.parametrize(
    "html, expected",
    [
        ("<h1>Login</h1>", "GEEKJOB_FORMAT"),
        (CARD.replace("Python Developer", " "), "GEEKJOB_FORMAT"),
        (CARD + '<a href="?page=3" rel="next">3</a>', "GEEKJOB_PAGINATION"),
        (CARD + '<a href="/vacancies/3" rel="next">3</a>', "GEEKJOB_PAGINATION"),
        (
            CARD + '<ul class="pagination"><li>'
            '<a href="https://example.org/vacancies/2" rel="next">2</a></li></ul>',
            "GEEKJOB_PAGINATION",
        ),
        (CARD + '<a href="https://example.org/vacancies?page=2">Далее</a>', "GEEKJOB_PAGINATION"),
    ],
)
def test_format_drift_or_unsafe_pagination_aborts_the_whole_read(html, expected):
    with pytest.raises(Fault, match=expected):
        parse(html)


def test_repeated_page_cannot_advance_checkpoint():
    pages = iter([CARD + NEXT, CARD])
    with client(lambda _: httpx.Response(200, html=next(pages))) as http:
        with pytest.raises(Fault, match="GEEKJOB_PAGINATION"):
            read(http, 3)
        assert len(http.attempts) == 2


def test_revocation_after_response_stops_processing_and_pagination():
    def verify():
        if http.attempts:
            raise Fault("RESTART_REQUIRED")

    with client(lambda _: httpx.Response(200, html=CARD + NEXT)) as http:
        with pytest.raises(Fault, match="RESTART_REQUIRED"):
            read(http, 2, check_access=verify)
        assert len(http.attempts) == 1


def test_sibling_vacancies_do_not_share_metadata():
    html = f"""
        <article class="vacancy">
            <li><a href="{JOB}">Python Developer</a>
                <span class="company">One</span>
                <span class="hiring-country">RU</span>
                <time itemprop="datePosted" datetime="2026-12-27T09:00:00Z"></time>
            </li>
            <a href="/vacancy/other">Python Lead</a>
        </article>"""
    first, other = parse(html).observations
    assert first.job_market == ("RU",) and first.company_name == "One" and first.published_at
    assert not other.job_market and other.company_name is None and not other.published_at


@pytest.mark.parametrize("label", ["Следующая страница", "Next"])
def test_icon_next_link_cannot_skip_a_page(label):
    with pytest.raises(Fault, match="GEEKJOB_PAGINATION"):
        parse(CARD + f'<a href="?page=3" aria-label="{label}"><b>→</b></a>')


@pytest.mark.parametrize(
    "content",
    [
        'Java Developer <span class="company">Python</span>',
        'Java <strong>Developer</strong> <span class="description">Python</span>',
        '<h2>Java <b>Developer</b><span itemprop="hiringOrganization">Python</span></h2>',
        '<span class="position">Java Developer</span><span class="description">Python</span>',
        '<h3><span itemprop="title">Java Developer</span></h3>',
        '<span class="company"><span class="title">Python</span></span>Java Developer',
    ],
)
def test_title_excludes_other_fields_even_inside_the_link(content):
    (row,) = parse(f'<a href="{JOB}">{content}</a>').observations
    assert row.job_title == "Java Developer"


@pytest.mark.parametrize(
    "content",
    [
        '<span class="company">Python</span>',
        '<span itemprop="description"><b>Python</b></span>',
        "<h2>Java Developer</h2><h3>Python Developer</h3>",
        'Java Developer <span class="unknown">Python</span>',
        '<h3>Java Developer <span class="unknown">Python</span></h3>',
    ],
)
def test_ambiguous_or_missing_title_is_not_accepted(content):
    with pytest.raises(Fault, match="GEEKJOB_FORMAT"):
        parse(f'<a href="{JOB}">{content}</a>')


@pytest.mark.parametrize(
    "additional",
    [
        '<meta itemprop="addressCountry" content="DE">',
        '<span><meta itemprop="addressCountry" content="Unknown"></span>',
        '<span itemprop="addressCountry">DE</span>',
        "<span>DE</span>",
    ],
)
def test_nested_conflicting_hiring_data_does_not_confirm_a_market(additional):
    html = f"""<a href="{JOB}"><h2>Java Developer</h2>
        <span class="hiring-country">
            <meta itemprop="addressCountry" content="RU">{additional}
        </span></a>"""
    (row,) = parse(html).observations
    assert row.job_market == ()

"""P04. Local, anonymous reads of the GeekJob catalogue only."""

import json
import re
from copy import copy
from datetime import datetime, timedelta

from bs4 import BeautifulSoup

from search_engine.domain.identity import UrlProfile, public_link
from search_engine.domain.market import ISO2, GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Fault

ORIGIN = "https://geekjob.ru"
_CATALOG = ORIGIN + "/vacancies"
FIELDS = frozenset({"source_url", "application_url", "company_name", "attribution_url"})
_JOB = UrlProfile(
    host="geekjob.ru",
    detail_path=r"/vacancy/[A-Za-z0-9][A-Za-z0-9_-]{0,127}",
    tracking_keys=frozenset(
        {"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
    ),
    drop_fragment=True,
)


def valid_job(url):
    return url.startswith(ORIGIN) and bool(re.fullmatch(_JOB.detail_path, url[len(ORIGIN) :]))


def _job_url(href):
    if href.startswith("/vacancy/"):
        href = ORIGIN + href
    if len(href) > 2048 or not href.startswith(ORIGIN + "/vacancy/"):
        return None
    try:
        return public_link(href, _JOB).comparison
    except ValueError:
        return None


def _text(element):
    value = " ".join(element.get_text(" ", strip=True).split())
    if not value or len(value) > 256 or not value.isprintable() or "://" in value or "@" in value:
        return None
    return value


def _title(link):
    # Keep metadata available on the original card, but never search its text.
    metadata = (
        ".company, .company-name, .description, .hiring-country, .salary, .location, time, "
        "[itemprop=hiringOrganization], [itemprop=description], [itemprop=datePosted]"
    )
    if link.css.match(metadata):
        return None
    content = copy(link)
    for field in content.select(metadata):
        field.extract()
    selector = "h2, h3, .title, .position, [itemprop=title]"
    headings = content.select(selector) or [content]
    names = set()
    for heading in headings:
        # Allow inline emphasis and nested title markup, but no unknown fields.
        for child in heading.find_all(True):
            if not child.attrs and child.name in {"b", "strong", "em", "i", "mark", "span", "br"}:
                continue
            if not child.css.match(selector):
                return None
        names.add(_text(heading))
    return names.pop() if len(names) == 1 else None


def _published(card, at):
    tag = card.select_one("time[itemprop=datePosted][datetime], meta[itemprop=datePosted][content]")
    if tag:
        try:
            stamp = datetime.fromisoformat(tag.get("datetime") or tag.get("content") or "")
            if stamp.utcoffset() is not None and stamp <= at:
                return stamp
        except ValueError:
            pass
    return None


def _market(card):
    # A city, company address or applicant residence alone does not establish hiring.
    evidence = []
    for field in card.select(".hiring-country"):
        # Compare every declaration, including visible text alongside machine-readable values.
        values = {
            place.get("content", place.get_text(" ", strip=True))
            for place in field.select("[itemprop=addressCountry]")
        }
        if field.has_attr("content"):
            values.add(field["content"])
        text = field.get_text(" ", strip=True)
        if text or not values:
            values.add(text)
        for value in values:
            value = re.sub(
                r"^(?:найм|страна найма|hiring)\s*:\s*", "", value.strip(), flags=re.IGNORECASE
            )
            country = "RU" if value.casefold() in {"россия", "рф", "russia"} else value.upper()
            if country not in ISO2:
                return classify((GeoEvidence(kind="CONFLICT", field="geekjob.hiring"),))
            evidence.append(
                GeoEvidence(kind="HIRING", field="geekjob.hiring", countries=(country,))
            )
    return classify(tuple(evidence))


def _card(link, url):
    card = link.find_parent(
        lambda tag: (
            tag.name in {"article", "li"}
            or {"vacancy", "vacancy-card"}.intersection(tag.get("class", ()))
        )
    )
    if not card:
        return link
    # Sibling vacancies in a shared container cannot lend each other metadata.
    for other in card.find_all("a", href=True):
        if "/vacancy/" in other["href"] and _job_url(other["href"]) != url:
            return link
    return card


def _observation(link, url, route, at, until):
    name = _title(link)
    if not name or name.casefold() in {"подробнее", "откликнуться", "открыть вакансию"}:
        return None
    normalize_title(name)
    card = _card(link, url)
    company = card.select_one(".company, .company-name, [itemprop=hiringOrganization]")
    market = _market(card)
    return Observation(
        route=route,
        source_key=url,
        source_url=url,
        application_url=url,
        attribution_url=ORIGIN,
        job_title=name,
        company_name=_text(company) if company else None,
        job_market=market.markets,
        market_reason=market.reason,
        published_at=_published(card, at),
        collected_at=at,
        valid_until=until,
        retain_until=until,
    )


def _is_next(link):
    labels = {"следующая", "следующая страница", "далее", "next", "next page", "go to next page"}
    return (
        "next" in link.get("rel", ())
        or link.get("aria-label", "").strip().casefold() in labels
        or link.get_text(strip=True).casefold() in labels
    )


def _title_links(soup):
    # A card can link to the same vacancy before its actual title.
    titles = {}
    for link in soup.select("p.vacancy-name a.title"):
        url = _job_url(link.get("href", ""))
        if not url:
            raise ValueError("Invalid vacancy title link")
        if url in titles and _title(titles[url]) != _title(link):
            raise ValueError("Conflicting vacancy titles")
        titles.setdefault(url, link)
    return titles


def _page(content, route, at, until, number):
    soup = BeautifulSoup(content.decode("utf-8"), "html.parser")
    titles = _title_links(soup)
    rows, keys = {}, set()
    more = False
    suffix = f"?page={number + 1}"
    allowed = {suffix, "/vacancies" + suffix, _CATALOG + suffix}
    path = f"/vacancies/{number + 1}"
    numbered = {path, ORIGIN + path}
    for link in soup.find_all(["a", "link"], href=True):
        href = link["href"]
        if href in allowed or (href in numbered and link.css.match("ul.pagination a")):
            more = True
        elif _is_next(link):
            raise Fault("GEEKJOB_PAGINATION")
        if link.name != "a" or not (url := _job_url(href)) or url in rows:
            continue
        keys.add(url)
        if len(keys) > 250:
            raise ValueError("Too many vacancies")
        if row := _observation(titles.get(url, link), url, route, at, until):
            rows[url] = row
    if not rows or rows.keys() != keys:
        raise ValueError("Missing vacancy or title")
    return rows, more


def read_catalog(http, access, *, check_access):
    if (http.route.provider_id, http.route.channel) != ("P04", "HTML"):
        raise Fault("WRONG_ROUTE")
    end = http.authorize(FIELDS)
    rows = {}
    received = 0
    for number in range(1, access.max_pages + 1):
        check_access()
        # Construct each URL locally, even for an absolute Next link.
        reply = http.get(_CATALOG if number == 1 else f"{_CATALOG}?page={number}")
        check_access()
        at = http.clock()
        until = min(end, at + timedelta(days=1))
        try:
            page, more = _page(reply.content, http.route, at, until, number)
        except (ValueError, AssertionError, RecursionError):
            raise Fault("GEEKJOB_FORMAT") from None
        if not page.keys() - rows.keys():
            raise Fault("GEEKJOB_PAGINATION")
        received += len(page)
        for url, row in page.items():
            rows.setdefault(url, row)
        if not more:
            break
    check_access()
    return Batch(
        tuple(rows.values()),
        received,
        0,
        received - len(rows),
        number,
        more,
        ("GEEKJOB_PAGE_LIMIT",) if more else (),
        tuple(http.attempts),
        cursor=json.dumps(
            {"pages": list(range(1, number + 1)), "max_pages": access.max_pages, "more": more}
        ),
    )

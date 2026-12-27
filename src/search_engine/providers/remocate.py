"""P13. Read only configured category pages, never follow a vacancy or email link."""

import json
import re
from dataclasses import dataclass
from datetime import timedelta

from bs4 import BeautifulSoup
from iso3166 import countries

from search_engine.domain.identity import UrlProfile, public_link
from search_engine.domain.market import ISO2, GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Fault
from search_engine.transport.mail import text_links

ORIGIN = "https://www.remocate.app"
FIELDS = frozenset(
    {
        "source_url",
        "application_url",
        "company_name",
        "attribution_url",
        "work_format",
        "relocation_required",
        "job_location",
    }
)
_JOB = UrlProfile(
    host="www.remocate.app",
    detail_path=r"/jobs/[a-z0-9][a-z0-9_-]{0,255}",
    tracking_keys=frozenset(
        {"utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
    ),
    drop_fragment=True,
)
_COUNTRIES = {c.name.casefold(): c.alpha2 for c in countries}
_COUNTRIES.update(
    {
        "russia": "RU",
        "uk": "GB",
        "united kingdom": "GB",
        "great britain": "GB",
        "usa": "US",
        "united states": "US",
        "uae": "AE",
        "czech republic": "CZ",
    }
)
_WORLD = {"world", "worldwide", "anywhere in the world"}
_BADGE = re.compile(
    r"(remote & relocation|remote|relocation|hiring)(?:[\s:·,–🌍🌎🌏-]+(.+))?", re.IGNORECASE
)


def valid_job(url):
    return url.startswith(ORIGIN) and bool(re.fullmatch(_JOB.detail_path, url[len(ORIGIN) :]))


def _job_url(href, *, relative):
    if relative and href.startswith("/jobs/"):
        href = ORIGIN + href
    if href.startswith("https://remocate.app/"):
        href = ORIGIN + href[len("https://remocate.app") :]
    if len(href) > 2048 or not href.startswith(ORIGIN + "/jobs/"):
        return None
    try:
        return public_link(href, _JOB).comparison
    except ValueError:
        return None


def _field(value):
    text = " ".join(value.split())
    if not text or len(text) > 256 or not text.isprintable() or "://" in text or "@" in text:
        return None
    return text


@dataclass(frozen=True)
class Card:
    title: str
    company: str | None = None
    remote: bool = False
    relocation: bool = False
    location: str | None = None
    evidence: tuple[GeoEvidence, ...] = ()

    def observation(self, route, url, at, until):
        market = classify(self.evidence)
        return Observation(
            route=route,
            source_key=url,
            source_url=url,
            application_url=url,
            attribution_url=ORIGIN,
            job_title=self.title,
            company_name=self.company,
            work_format="REMOTE" if self.remote else None,
            relocation_required=True if self.relocation else None,
            job_location=self.location,
            job_market=market.markets,
            market_reason=market.reason,
            collected_at=at,
            valid_until=until,
            retain_until=until,
        )


def _card(title, company=None, labels=()):
    title = _field(title)
    if not title or title.casefold() in {"apply", "apply now", "view job", "read more", "details"}:
        return None
    normalize_title(title)
    kinds, locations, evidence = set(), set(), []
    for index, label in enumerate(labels):
        match = _BADGE.fullmatch(label)
        if not match:
            continue
        badges = match[1].lower().split(" & ")
        kinds.update(badges)
        kind = badges[-1]
        place = match[2] or (labels[index + 1] if index + 1 < len(labels) else "")
        place = place.lstrip("🌍🌎🌏 ").strip()
        country = place if place in ISO2 else _COUNTRIES.get(place.casefold())
        if country:
            locations.add(place)
            # A remote work location alone may only restrict the applicant's residence.
            if kind in {"relocation", "hiring"}:
                evidence.append(
                    GeoEvidence(
                        kind="WORKSITE" if kind == "relocation" else "HIRING",
                        field="remocate." + kind,
                        countries=(country,),
                    )
                )
        elif place.casefold() in _WORLD and kind != "relocation":
            locations.add("Worldwide")
            evidence.append(GeoEvidence(kind="WORLDWIDE", field="remocate.world"))
        elif place in {"Europe", "Asia", "LATAM", "EMEA", "North America"}:
            locations.add(place)
    if len(locations) > 1 or ("relocation" in kinds and "Worldwide" in locations):
        evidence = [GeoEvidence(kind="CONFLICT", field="remocate.location")]
    return Card(
        title,
        company,
        "remote" in kinds,
        "relocation" in kinds,
        next(iter(locations)) if len(locations) == 1 else None,
        tuple(evidence),
    )


def _html_card(link):
    # A category card can be a whole linked block, or a heading inside an article.
    block = link
    if not link.find(["h2", "h3"]):
        container = link.find_parent(["article", "li"]) or link.find_parent("div")
        if container and len(container.find_all("a", href=True, limit=2)) == 1:
            block = container
    heading = block.select_one("h2, h3, .job-title, [itemprop=title]")
    if not heading:
        if link.find(["div", "p"]):
            return None
        return _card(link.get_text(strip=False))
    company = block.select_one(".company, .company-name, [itemprop=hiringOrganization]")
    if not company:
        company = heading.find_next_sibling("p")
    name = _field(company.get_text(" ", strip=True)) if company else None
    title = heading.get_text(" ", strip=True)
    labels = [
        text.strip()
        for text in block.strings
        if text.strip()
        and not any(parent is heading or parent is company for parent in text.parents)
    ]
    return _card(title, name, labels)


def _html(body):
    if "<a" not in body.lower():
        raise ValueError("No links")
    try:
        return BeautifulSoup(body, "html.parser")
    except (AssertionError, RecursionError, ValueError):
        raise ValueError("Invalid markup") from None


def _anchors(soup):
    for link in soup.find_all("a", href=True):
        yield link["href"], link


def _cards(links, *, catalog=False):
    cards, keys = {}, set()
    digest_only = False
    for href, content in links:
        url = _job_url(href, relative=catalog)
        if not url:
            if not catalog and re.fullmatch(
                r"https://(?:www\.)?remocate\.app/(?:job-categories/[a-z0-9-]+|jobs)/?(?:\?[^#]*)?",
                href,
            ):
                digest_only = True
            continue
        if url in cards:
            continue
        keys.add(url)
        if len(keys) > 250:
            raise ValueError("Too many cards")
        card = _card(content) if isinstance(content, str) else _html_card(content)
        if card:
            cards[url] = card
    if (not cards and not digest_only) or cards.keys() != keys:
        raise ValueError("Missing vacancy title or link")
    return cards


def decode_digest(mime, body):
    links = _anchors(_html(body)) if mime == "text/html" else text_links(body)
    return _cards(links)


def _has_next(soup, path, number):
    # Only accept the immediate successor within this category. Build the URL locally.
    target = f"?page={number + 1}"
    allowed = {target, path + target, ORIGIN + path + target}
    found = False
    for link in soup.find_all(["a", "link"], href=True):
        if link["href"] in allowed:
            found = True
        elif (
            "next" in link.get("rel", ())
            or link.get("aria-label", "").casefold() in {"next", "next page", "go to next page"}
            or link.get_text(strip=True).casefold() in {"next", "next page", "next →"}
        ):
            raise Fault("REMOCATE_PAGINATION")
    return found


def read_catalog(http, access, *, check_access):
    if (http.route.provider_id, http.route.channel) != ("P13", "HTML"):
        raise Fault("WRONG_ROUTE")
    end = http.authorize(FIELDS)
    path = "/job-categories/" + access.category
    rows, visited = {}, []
    received = 0
    for number in range(1, access.max_pages + 1):
        check_access()
        suffix = f"?page={number}" if number > 1 else ""
        reply = http.get(ORIGIN + path + suffix)
        at = http.clock()
        check_access()
        try:
            soup = _html(reply.content.decode("utf-8"))
            cards = _cards(_anchors(soup), catalog=True)
            more = _has_next(soup, path, number)
        except ValueError:
            raise Fault("REMOCATE_FORMAT") from None
        if not cards.keys() - rows.keys():
            raise Fault("REMOCATE_PAGINATION")
        visited.append(number)
        received += len(cards)
        for url, card in cards.items():
            if url not in rows:
                rows[url] = card.observation(http.route, url, at, min(end, at + timedelta(days=1)))
        if not more:
            break
    check_access()
    return Batch(
        tuple(rows.values()),
        received,
        0,
        received - len(rows),
        len(visited),
        more,
        ("REMOCATE_PAGE_LIMIT",) if more else (),
        tuple(http.attempts),
        cursor=json.dumps({"pages": visited, "max_pages": access.max_pages, "more": more}),
    )

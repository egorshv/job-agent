"""Parse exported notices and API pages offline. Never retrieve content from the supplied URLs."""

import json
import re
from dataclasses import dataclass, field
from email import policy
from email.errors import MessageError
from email.parser import BytesParser
from hashlib import sha256
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from backend.scraper._shared.html_text import html_to_text
from bs4 import BeautifulSoup
from lxml import etree

SourceId = Literal["hh_notifications", "habr_notifications", "himalayas"]
MARKETS = {"hh_notifications": "ru", "habr_notifications": "ru", "himalayas": "international"}
MAX_ITEMS = 100
MAX_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class Item:
    external_id: str
    url: str
    title: str
    company: str = ""
    description: str = ""
    attributes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class NoticeFormat:
    domain: str
    path: str
    regions: bool = False

    def normalize(self, url):
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        host = parts.netloc.lower()
        regional = self.regions and re.fullmatch(r"[a-z0-9-]+\.hh\.ru", host)
        if parts.scheme != "https" or (host != self.domain and not regional):
            return None
        match = re.fullmatch(f"/{self.path}/([0-9]{{1,24}})/?", parts.path)
        if not match:
            return None
        key = match[1]
        return key, f"https://{self.domain}/{self.path}/{key}"


NOTICES = {
    "hh_notifications": NoticeFormat("hh.ru", "vacancy", regions=True),
    "habr_notifications": NoticeFormat("career.habr.com", "vacancies"),
}


def card_details(anchor, fmt, key):
    # HH sends a table per card, with a second button linking to the same vacancy.
    # Only extract nearby job fields, never message headers, signatures or image URLs.
    card = anchor.find_parent(["table", "article", "li"])
    if card is None:
        return "", {}
    # Avoid borrowing the employer or workplace from a neighbouring job card.
    for other in card.find_all("a", href=True):
        normalized = fmt.normalize(other["href"])
        if normalized and normalized[0] != key:
            return "", {}
    paragraphs = [" ".join(p.stripped_strings)[:240] for p in card.find_all("p", limit=6)]
    title = " ".join(anchor.stripped_strings)
    locations = []
    attrs = {}
    company = ""
    for line in paragraphs:
        if "@" in line or "://" in line or line == title:
            continue
        if re.search(r"₽|руб|USD|RUB|EUR|[$€]", line, re.I):
            attrs["salary"] = line
        elif re.match(
            r"^(?:можно |полностью )?(?:удал[её]н|гибрид|дистанцион|из офиса|remote|hybrid)",
            line,
            re.I,
        ):
            locations.append(line)
        elif not company and line:
            company, _, place = line.partition(",")
            if place.strip():
                locations.append(place.strip())
    if locations:
        attrs["location"] = ", ".join(locations)
    return company.strip(), attrs


def notice_items(fmt: NoticeFormat, raw: bytes):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    found = {}
    for subtype in ("html", "plain"):
        part = message.get_body(preferencelist=(subtype,))
        if part is None or part.get_filename():
            continue
        body = part.get_content()
        if subtype == "html":
            soup = BeautifulSoup(body, "html.parser")
            links = (
                (a["href"], a.get_text(" ", strip=True), a) for a in soup.find_all("a", href=True)
            )
        else:
            links = (
                (match[0].rstrip(".,)"), line[: match.start()].strip(" -—:"), None)
                for line in body.splitlines()
                for match in re.finditer(r'https://[^\s<>"]+', line)
            )
        for url, label, anchor in links:
            normalized = fmt.normalize(url)
            if normalized:
                key, link = normalized
                title = " ".join(label.split())[:300]
                if "://" in title or not title:
                    title = f"{fmt.domain} #{key}"
                if key in found and not found[key].title.startswith(fmt.domain):
                    continue
                if title.casefold() in ("посмотреть вакансию", "откликнуться", "view job", "apply"):
                    continue
                company, attrs = card_details(anchor, fmt, key) if anchor else ("", {})
                found[key] = Item(key, link, title, company, attributes=attrs)
    if not found:
        raise ValueError("No known vacancy links")
    return list(found.values())


def himalayas_items(raw: bytes):
    page = json.loads(raw)
    if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
        raise ValueError("Expected a jobs page")
    items = {}
    for row in page["jobs"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid job")
        title = row["title"].strip()
        company = row["companyName"].strip()
        description = row.get("description") or ""
        url = clean_job_url(row.get("applicationLink") or row.get("guid"))
        if not title or not company or not isinstance(description, str):
            raise ValueError("Unsupported listing")
        places = row.get("locationRestrictions")
        if places is not None and (
            not isinstance(places, list) or not all(isinstance(p, str) for p in places)
        ):
            raise ValueError("Invalid locations")
        attrs = {
            "remote": True,
            "countries": places if places else (["Worldwide"] if places == [] else []),
        }
        attrs["location"] = ", ".join(attrs["countries"])
        low, high = row.get("minSalary"), row.get("maxSalary")
        if any(
            n is not None and (type(n) not in (int, float) or not 0 <= n < 1e12)
            for n in [low, high]
        ):
            raise ValueError("Invalid salary")
        if low or high:
            period = {"annual": "year", "annually": "year", "monthly": "month"}.get(
                str(row.get("salaryPeriod")).lower()
            )
            currency = str(row.get("currency") or "")[:8].upper()
            basis = str(row.get("salaryBasis") or "").lower()
            attrs.update(
                salary_min=low,
                salary_max=high,
                period=period,
                currency=currency,
                basis=basis,
                salary=f"{low or '?'}–{high or '?'} {currency} {period or ''} {basis}".strip(),
            )
        key = (
            urlsplit(url).path
            if url.startswith("https://himalayas.app/")
            else sha256(url.encode()).hexdigest()
        )
        items[key] = Item(key, url, title, company, html_to_text(description), attrs)
    return list(items.values())


def parse_page(source: SourceId, raw: bytes) -> list[Item]:
    try:
        if source.startswith("rss:"):
            items = rss_items(raw)
        elif source == "himalayas":
            items = himalayas_items(raw)
        else:
            items = notice_items(NOTICES[source], raw)
        if len(items) > MAX_ITEMS:
            raise ValueError("Too many jobs in one page")
        for item in items:
            text = (
                json.dumps(item.attributes, ensure_ascii=False)
                + item.title
                + item.company
                + item.url
                + item.description
            )
            if "\x00" in text or "\\u0000" in text or len(item.external_id.encode()) > 1800:
                raise ValueError("Invalid text")
            text.encode("utf-8")
        return items
    except (ValueError, AttributeError, TypeError, LookupError, MessageError, RecursionError):
        raise ValueError("PARSER_CHANGED") from None


def clean_job_url(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 2048 or re.search(r'[\s<>"\\]', raw):
        raise ValueError("Invalid URL")
    url = urlsplit(raw)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.port not in (None, 443)
        or not url.path.strip("/")
    ):
        raise ValueError("Expected an HTTPS listing URL")
    for fmt in NOTICES.values():
        normalized = fmt.normalize(raw)
        if normalized:
            return normalized[1]
    query = urlencode(
        [
            (k, v)
            for k, v in parse_qsl(url.query)
            if not k.lower().startswith("utm_")
            and k.lower() not in ("ref", "source", "email_hash", "token", "email")
        ]
    )
    return url._replace(
        netloc=url.hostname.lower(), path=url.path.rstrip("/"), query=query, fragment=""
    ).geturl()


def rss_items(raw: bytes):
    try:
        root = etree.fromstring(
            raw, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
        )
    except etree.XMLSyntaxError:
        raise ValueError("Malformed feed") from None
    if root.getroottree().docinfo.doctype or etree.QName(root).localname not in (
        "rss",
        "feed",
        "RDF",
    ):
        raise ValueError("Unsupported feed")
    if etree.QName(root).localname == "rss" and root.find("channel") is None:
        raise ValueError("Missing channel")
    rows = {}
    for node in root.xpath("//*[local-name()='item' or local-name()='entry']"):
        fields = {}
        for child in node:
            if not isinstance(child.tag, str):
                continue
            name = etree.QName(child).localname
            if name == "link" and child.get("rel", "alternate") == "alternate":
                fields["url"] = child.get("href") or (child.text or "").strip()
            elif name in (
                "title",
                "description",
                "summary",
                "content",
                "region",
                "company",
                "salary",
            ):
                fields[name] = "".join(child.itertext()).strip()
        url = clean_job_url(fields["url"])
        title = fields["title"]
        company = fields.get("company", "")
        if not company and urlsplit(url).hostname == "weworkremotely.com" and ": " in title:
            company, title = title.split(": ", 1)
        if not title:
            raise ValueError("Missing title")
        description = html_to_text(
            fields.get("description") or fields.get("content") or fields.get("summary", "")
        )
        region = fields.get("region", "")
        attrs = {"location": region, "salary": fields.get("salary", "")}
        if urlsplit(url).hostname == "weworkremotely.com":
            attrs["remote"] = True
            if region:
                attrs["countries"] = [p.strip() for p in region.split(",") if p.strip()]
        key = sha256(url.encode()).hexdigest()
        rows[key] = Item(key, url, title, company, description, attrs)
    return list(rows.values())

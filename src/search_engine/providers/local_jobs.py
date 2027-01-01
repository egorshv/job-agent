"""Bounded mappings for the operator's XML feed and saved searches."""

import json
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit

from search_engine.domain.freshness import DAILY_DIGEST, SIX_HOUR_XML, WEEKLY_DIGEST
from search_engine.domain.market import GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers import career_boards, geekjob, hirify, remocate, remoteok
from search_engine.providers.batch import Batch
from search_engine.providers.catalog import CAREER_BOARDS
from search_engine.providers.remote_job import download
from search_engine.providers.telegram import valid_post
from search_engine.transport.http import Fault
from search_engine.transport.mail import Gmail, text_links

CREDIT = {
    "P02": hirify.ORIGIN,
    "P12": "https://himalayas.app",
    "P14": "https://remote-job.ru",
    "P03": "https://hh.ru",
    "P04": geekjob.ORIGIN,
    "P13": remocate.ORIGIN,
    "ROK": remoteok.ORIGIN,
}
_REMOTE = re.compile(r"/vacancy/(?:show/)?([1-9][0-9]{0,18})(?:/[\w-]+)?/?")
_HH = re.compile(r"/vacancy/([1-9][0-9]{0,18})/?")
_FIELDS = frozenset({"source_url", "application_url", "company_name", "attribution_url"})


def valid_link(provider, url):
    if not isinstance(url, str) or len(url) > 2048:
        return False
    if provider in CAREER_BOARDS:
        return bool(career_boards.listing(provider, url))
    if provider == "P04":
        return geekjob.valid_job(url)
    if provider == "P02":
        return hirify.valid_job(url)
    if provider == "P13":
        return remocate.valid_job(url)
    if provider == "ROK":
        return remoteok.valid_job(url)
    if provider == "P12":
        return bool(
            re.fullmatch(
                r"https://himalayas\.app/companies/[\w-]+/jobs/[\w-]+\?utm_source=api",
                url,
                re.ASCII,
            )
        )
    if provider == "P03":
        return bool(re.fullmatch(r"https://hh\.ru/vacancy/[1-9][0-9]{0,18}", url))
    return (
        provider == "P14"
        and url.startswith(CREDIT["P14"] + "/")
        and bool(_REMOTE.fullmatch(url.removeprefix(CREDIT["P14"])))
    )


def valid_listing(provider, url, attribution):
    if provider in CAREER_BOARDS:
        match = career_boards.listing(provider, url)
        return bool(match and match["board"] == attribution)
    if provider == "TG":
        return valid_post(url, attribution)
    return valid_link(provider, url) and attribution == CREDIT[provider]


def _field(text):
    value = " ".join(text.split())
    if not value or not value.isprintable() or len(value) > 512:
        raise Fault("SCHEMA_ERROR")
    return value


def _row(http, key, url, title, at, until, evidence, company=None):
    provider = http.route.provider_id
    if not valid_link(provider, url):
        raise Fault("INVALID_LINK")
    title = _field(title)
    normalize_title(title)
    market = classify(evidence)
    return Observation(
        route=http.route,
        source_key=key,
        job_title=title,
        company_name=company,
        source_url=url,
        application_url=url,
        attribution_url=CREDIT[provider],
        job_market=market.markets,
        market_reason=market.reason,
        collected_at=at,
        valid_until=until,
        retain_until=until,
    )


def _created(value):
    try:
        time = datetime.fromisoformat(
            re.sub(r"\s+GMT([+-])(\d{1,2})$", lambda m: f"{m[1]}{int(m[2]):02}:00", value.strip())
        )
        if time.utcoffset() is None:
            raise ValueError
        return time
    except ValueError:
        raise Fault("FEED_TIMESTAMP") from None


def _location(locations, scope):
    if locations:
        if all(
            x.split(",")[0].strip().casefold()
            in {"ru", "россия", "российская федерация", "russia", "russian federation"}
            for x in locations
        ):
            return (GeoEvidence(kind="WORKSITE", field="address.location", countries=("RU",)),)
        return ()
    if scope:
        return (GeoEvidence(kind="HIRING", field="feed.scope", countries=("RU",)),)
    return ()


def _decode_feed(http, events, scope, previous):
    stack, rows = [], {}
    created = None
    block = False
    prefix = ("source", "vacancies", "vacancy")
    for event, node in events:
        if event == "start":
            stack.append(node.tag)
            path = tuple(stack)
            if len(path) == 1:
                if node.tag != "source":
                    raise Fault("FEED_SCHEMA")
                created = _created(node.get("creation-time", ""))
                now = http.clock()
                if not created <= now < created + SIX_HOUR_XML or (previous and created < previous):
                    raise Fault("FEED_TIMESTAMP")
                until = min(created + SIX_HOUR_XML, http.authorize(_FIELDS))
            elif len(path) == 2:
                if node.tag != "vacancies" or block:
                    raise Fault("FEED_SCHEMA")
                block = True
            elif len(path) == 3:
                if path != prefix:
                    raise Fault("FEED_SCHEMA")
                fields, locations = {}, []
            elif node.tag == "vacancy":
                raise Fault("FEED_SCHEMA")
            continue
        path = tuple(stack)
        stack.pop()
        tail = path[3:]
        if tail in (("url",), ("job-name",), ("company", "name")):
            if node.tag in fields or len(node):
                raise Fault("FEED_SCHEMA")
            fields[node.tag] = _field(node.text or "")
        elif tail in (
            ("address", "location"),
            ("addresses", "address", "location"),
            ("address", "country"),
            ("country",),
        ):
            locations.append(_field(node.text or ""))
        elif path == prefix:
            uri = urlsplit(fields.get("url", ""))
            match = _REMOTE.fullmatch(uri.path)
            if (
                uri.scheme not in ("https", "http")
                or uri.netloc not in ("remote-job.ru", "www.remote-job.ru")
                or not match
                or not fields.get("job-name")
                or match[1] in rows
            ):
                raise Fault("FEED_SCHEMA")
            rows[match[1]] = _row(
                http,
                match[1],
                CREDIT["P14"] + uri.path,
                fields["job-name"],
                created,
                until,
                _location(locations, scope),
                fields.get("name"),
            )
    if not rows or stack or not block:
        raise Fault("FEED_INCOMPLETE")
    return tuple(rows.values()), created


def read_feed(http, cursor, access):
    http.authorize(_FIELDS)
    stamp, etag = json.loads(cursor) if cursor else (None, None)
    previous = _created(stamp) if stamp else None
    result = download(
        http,
        access.feed_url.get_secret_value(),
        lambda events: _decode_feed(http, events, access.verified_ru_hiring_scope, previous),
        etag=etag,
    )
    if result is None:
        return Batch((), 0, 0, 0, 1, False, ("NOT_MODIFIED",), tuple(http.attempts), cursor=cursor)
    rows, created = result.data
    tag = result.etag
    if tag and (not tag.isascii() or not tag.isprintable() or len(tag) > 512):
        tag = None
    return Batch(
        rows,
        len(rows),
        0,
        0,
        1,
        False,
        (),
        tuple(http.attempts),
        cursor=json.dumps([created.isoformat(), tag]),
        replace_feed=True,
    )


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.href = None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href")
            self.text = []

    def handle_data(self, data):
        if self.href:
            self.text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((self.href, "".join(self.text)))
            self.href = None


def _digest(mime, body):
    if mime == "text/html":
        parser = _Anchors()
        parser.feed(body)
        parser.close()
        links = parser.links
    else:
        links = text_links(body)
    jobs = {}
    digest_only = False
    vacancies = set()
    for href, text in links:
        url = urlsplit(href)
        if url.scheme not in ("https", "http") or not re.fullmatch(
            r"(?:[a-z0-9-]+\.)*hh\.ru", url.netloc
        ):
            continue
        if url.path.rstrip("/") in {"/search/vacancy", "/applicant/autosearch"}:
            digest_only = True
        match = _HH.fullmatch(url.path)
        if not match:
            continue
        vacancies.add(match[1])
        title = " ".join(text.split())
        if (
            not title
            or "://" in title
            or title.casefold()
            in {
                "откликнуться",
                "подробнее",
                "посмотреть",
                "перейти",
                "смотреть вакансию",
                "открыть вакансию",
            }
        ):
            continue
        jobs.setdefault(match[1], _field(title))
    if vacancies != jobs.keys() or (not jobs and not digest_only):
        raise ValueError
    return jobs


def read_mail(http, cursor, access, token, *, check_access=None, history=DAILY_DIGEST):
    weekly = http.route.provider_id == "P13"
    window = WEEKLY_DIGEST if weekly else history
    end = http.authorize(remocate.FIELDS if weekly else _FIELDS)
    client = Gmail(
        http,
        token=token,
        label="jobs/remocate" if weekly else "jobs/hh",
        sender=access.sender,
        profile_units=10,
        label_units=10,
        max_pages=2,
        check_access=check_access,
    )
    batch = client.sync(
        remocate.decode_digest if weekly else _digest,
        history_id=cursor,
        mailbox=access.mailbox,
        since=http.clock() - window,
    )
    rows = {}
    received = 0
    warnings = set()
    if batch.recovered:
        warnings.add("HISTORY_RECOVERED")
    if batch.skipped:
        warnings.add("MAIL_SKIPPED")
    if not batch.deliveries:
        warnings.add("NO_NEW_MAIL")
    evidence = (GeoEvidence(kind="HIRING", field="subscription.scope", countries=("RU",)),)
    for message, jobs in batch.deliveries:
        at = batch.received_at[message]
        if not jobs:
            warnings.add("DIGEST_LINK_ONLY")
        for key, card in jobs.items():
            received += 1
            if key in rows and at <= rows[key].collected_at:
                continue
            until = min(end, at + window)
            if weekly:
                rows[key] = card.observation(http.route, key, at, until)
            else:
                rows[key] = _row(
                    http,
                    key,
                    CREDIT["P03"] + "/vacancy/" + key,
                    card,
                    at,
                    until,
                    evidence,
                )
    if check_access:
        check_access()
    return Batch(
        tuple(rows.values()),
        received,
        0,
        received - len(rows),
        1,
        False,
        tuple(sorted(warnings)),
        tuple(http.attempts),
        cursor=batch.history_id,
    )

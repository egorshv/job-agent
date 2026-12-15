"""Read-only feed and IMAP clients. No downloaded links are followed."""

import hashlib
import imaplib
import re
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parseaddr

import httpx

from .config import Connections, Criteria
from .sources import MAX_BYTES, Item, parse_page


class SourceError(Exception):
    """Only opaque codes from our own code are exposed as diagnostics."""


@dataclass
class Page:
    items: list[Item]
    cursor: dict
    errors: int = 0


def available(criteria: Criteria):
    sources = criteria.sources
    if "ru" in criteria.markets:
        for name in ("hh_notifications", "habr_notifications"):
            if getattr(sources, name).enabled:
                yield name
    if "international" in criteria.markets:
        if sources.himalayas.enabled:
            yield "himalayas"
        for name in dict.fromkeys(sources.publisher_feeds):
            yield f"rss:{name}"


def download(url, *, params=None, headers=None):
    for attempt in range(3):
        try:
            with httpx.stream(
                "GET", url, params=params, headers=headers, timeout=15, follow_redirects=False
            ) as response:
                if response.status_code == 429:
                    raise SourceError("RATE_LIMITED")
                if response.status_code == 304:
                    return b"", response.headers
                if response.status_code >= 500:
                    raise SourceError("HTTP_ERROR")
                if response.status_code != 200:
                    raise SourceError("SOURCE_REJECTED")
                data = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise SourceError("PAGE_TOO_LARGE")
                if not data:
                    raise SourceError("PARSER_CHANGED")
                return bytes(data), response.headers
        except SourceError as error:
            if str(error) != "HTTP_ERROR" or attempt == 2:
                raise
        except httpx.HTTPError:
            if attempt == 2:
                raise SourceError("NETWORK_ERROR") from None
        time.sleep(2**attempt)


def parse(source, raw):
    try:
        return parse_page(source, raw)
    except ValueError:
        raise SourceError("PARSER_CHANGED") from None


def himalayas(cursor):
    # The upstream search endpoint returns 20 records per page in recency order.
    # Always reread the head. Continue through older pages until a known item.
    items = {}
    for number in range(1, 6):
        if number > 1:
            time.sleep(1)
        raw, _ = download(
            "https://himalayas.app/jobs/api/search",
            params={"q": "Python", "sort": "recent", "page": number},
        )
        batch = parse("himalayas", raw)
        for item in batch:
            items[item.external_id] = item
        if len(batch) < 20 or cursor.get("head") in items:
            break
    return Page(list(items.values()), {"head": next(iter(items), cursor.get("head"))})


def rss(source, config, cursor):
    url = config.feeds.get(source.split(":", 1)[1])
    if not url:
        raise SourceError("NOT_CONFIGURED")
    key = hashlib.sha256(url.encode()).hexdigest()
    headers = {}
    if cursor.get("feed") == key and cursor.get("etag"):
        headers["If-None-Match"] = cursor["etag"]
    raw, meta = download(url, headers=headers)
    if not raw:
        return Page([], cursor)
    return Page(parse(source, raw), {"feed": key, "etag": meta.get("etag", "")[:200]})


def peek(mail, uid, fields):
    code, parts = mail.uid("fetch", str(uid), fields)
    if code != "OK":
        raise SourceError("MAIL_FETCH_ERROR")
    for part in parts:
        if isinstance(part, tuple) and isinstance(part[1], bytes):
            return part[1]
    raise SourceError("MAIL_FETCH_ERROR")


def notices(source: str, settings: Connections, criteria: Criteria, cursor: dict, now: datetime):
    if not settings.can_read:
        raise SourceError("NOT_CONFIGURED")
    folder = getattr(criteria.sources, source).mailbox_label
    if not re.fullmatch(r"[A-Za-z0-9 _./-]+", folder):
        raise SourceError("INVALID_FOLDER")
    domain = "hh.ru" if source == "hh_notifications" else "habr.com"
    with imaplib.IMAP4_SSL(
        settings.imap_host, settings.imap_port, ssl_context=ssl.create_default_context(), timeout=15
    ) as mail:
        mail.login(settings.imap_user, settings.imap_password)
        if mail.select(f'"{folder}"', readonly=True)[0] != "OK":
            raise SourceError("FOLDER_NOT_FOUND")
        validity = mail.response("UIDVALIDITY")[1][0]
        if not validity:
            raise SourceError("MAIL_FETCH_ERROR")
        key = hashlib.sha256(
            f"{settings.imap_host}:{settings.imap_user}:{folder}:{validity!r}".encode()
        ).hexdigest()
        last = cursor.get("uid", 0) if cursor.get("mailbox") == key else 0
        # UID n:* can return the previous last UID when n is beyond the mailbox.
        since = (now - timedelta(days=7)).strftime("%d-%b-%Y")
        limit = f"UID {last + 1}:*" if last else f"SINCE {since}"
        code, data = mail.uid("search", None, f'({limit} FROM "{domain}")')
        if code != "OK":
            raise SourceError("MAIL_FETCH_ERROR")
        ids = sorted(uid for uid in map(int, data[0].split()) if uid > last)
        items = {}
        errors = 0
        for uid in ids[:50]:
            raw = peek(mail, uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
            header = BytesHeaderParser(policy=policy.default).parsebytes(raw)
            host = parseaddr(str(header.get("From", "")))[1].split("@")[-1].lower()
            subject = str(header.get("Subject", "")).lower()
            last = uid
            if host != domain and not host.endswith("." + domain):
                continue
            # A shared INBOX can also contain private replies to applications.
            if folder.upper() == "INBOX":
                pattern = (
                    r"ваканси.*подписк|подборк.*ваканс|автопоиск|новые ваканс|job alert|new jobs"
                )
                if not re.search(pattern, subject):
                    continue
            data = peek(mail, uid, f"(BODY.PEEK[]<0.{MAX_BYTES + 1}>)")
            try:
                if len(data) > MAX_BYTES:
                    raise SourceError("MESSAGE_TOO_LARGE")
                for item in parse(source, data):
                    items[item.external_id] = item
            except SourceError:
                errors += 1
        return Page(list(items.values()), {"mailbox": key, "uid": last}, errors)


def fetch(source, settings, criteria, cursor, now):
    if source == "himalayas":
        return himalayas(cursor)
    if source.startswith("rss:"):
        return rss(source, settings, cursor)
    try:
        return notices(source, settings, criteria, cursor, now)
    except imaplib.IMAP4.error:
        raise SourceError("MAIL_ACCESS_ERROR") from None
    except OSError:
        raise SourceError("NETWORK_ERROR") from None

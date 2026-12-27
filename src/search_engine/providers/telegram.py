"""Bounded, anonymous reads of explicitly configured public Telegram previews."""

import json
import re
from collections import deque
from datetime import datetime
from html.parser import HTMLParser
from time import monotonic, sleep

from search_engine.domain.freshness import DAILY_DIGEST
from search_engine.domain.market import ISO2, GeoEvidence, classify
from search_engine.domain.title import normalize_title
from search_engine.ports import Observation
from search_engine.providers.batch import Batch
from search_engine.transport.http import Fault

TELEGRAM_PER_MINUTE = 30
_NAME = r"[a-z][a-z0-9_]{4,31}"
_ID = r"[1-9][0-9]{0,18}"
_FIELDS = frozenset({"source_url", "application_url", "company_name", "attribution_url"})


def channel_name(value: str) -> str:
    name = value.removeprefix("@")
    if not re.fullmatch(_NAME, name, re.IGNORECASE | re.ASCII) or name.lower().endswith("bot"):
        raise ValueError("Expected a public channel name")
    return name.lower()


def valid_post(url, attribution):
    return (
        isinstance(url, str)
        and bool(re.fullmatch(rf"https://t\.me/{_NAME}/{_ID}", url))
        and attribution == url.rsplit("/", 1)[0]
    )


class _Preview(HTMLParser):
    """Only the message text and its own timestamp, never link previews or replies."""

    def __init__(self, channel):
        super().__init__()
        self.channel = channel
        self.posts = {}
        self.before = None
        self.depth = self.text_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "a" and "tme_messages_more" in classes and not self.depth:
            # Construct the next URL ourselves. Never request a link from the page.
            before = attrs.get("data-before") or ""
            if re.fullmatch(_ID, before):
                self.before = int(before)
        if tag == "div":
            if "tgme_widget_message" in classes:
                key = (attrs.get("data-post") or "").lower()
                if self.depth or not re.fullmatch(rf"{self.channel}/{_ID}", key):
                    raise Fault("TELEGRAM_FORMAT")
                self.number = int(key.split("/")[1])
                self.parts = []
                self.timestamp = None
                self.depth = 1
            elif self.depth:
                self.depth += 1
                if "tgme_widget_message_text" in classes:
                    self.text_depth = self.depth
        elif self.depth and tag == "time" and not self.text_depth:
            self.timestamp = attrs.get("datetime")
        elif self.text_depth and tag == "br":
            self.parts.append("\n")

    def handle_data(self, data):
        if self.text_depth:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag != "div" or not self.depth:
            return
        if self.depth == self.text_depth:
            self.text_depth = 0
        self.depth -= 1
        if not self.depth:
            if self.number in self.posts or len(self.posts) >= 100:
                raise Fault("TELEGRAM_FORMAT")
            published = datetime.fromisoformat(self.timestamp or "")
            if published.utcoffset() is None:
                raise Fault("TELEGRAM_FORMAT")
            self.posts[self.number] = (published, "".join(self.parts))

    def parse(self, content):
        try:
            self.feed(content.decode("utf-8"))
            self.close()
        except (ValueError, AssertionError):
            raise Fault("TELEGRAM_FORMAT") from None
        if self.depth or not self.posts:
            raise Fault("TELEGRAM_FORMAT")
        return self.posts


_POSITION = re.compile(
    r"(?:вакансия|позиция|должность|vacancy|position|role|job title)\s*[:—–-]\s*(.+)", re.IGNORECASE
)
_COMPANY = re.compile(r"(?:компания|работодатель|company|employer)\s*[:—–-]\s*(.+)", re.IGNORECASE)
_ROLE = re.compile(
    r"\b(?:[\w-]*(?:разработчик|программист|инженер|аналитик|тестировщик|менеджер|дизайнер|архитектор)"
    r"|developer|engineer|programmer|analyst|scientist|designer|manager|architect|lead|devops|sre|qa|backend|frontend|fullstack)\b",
    re.IGNORECASE,
)
_SKIP = re.compile(
    r"(?:^|\s)#?(?:резюме|ищу работу|ищу проект|реклама|дайджест|подборка вакансий|вакансия закрыта|vacancy closed|resume)\b",
    re.IGNORECASE,
)
_GEO = re.compile(
    r"(найм|география найма|страна найма|hiring|hiring location|место работы|локация|location|офис|worksite|город|формат работы|формат)"
    r"\s*[:—–-]\s*(.+)",
    re.IGNORECASE,
)
_COUNTRIES = {
    "рф": "RU",
    "россия": "RU",
    "российская федерация": "RU",
    "russia": "RU",
    "казахстан": "KZ",
    "kazakhstan": "KZ",
    "беларусь": "BY",
    "belarus": "BY",
    "грузия": "GE",
    "georgia": "GE",
    "армения": "AM",
    "armenia": "AM",
    "кипр": "CY",
    "cyprus": "CY",
    "сербия": "RS",
    "serbia": "RS",
    "польша": "PL",
    "poland": "PL",
    "германия": "DE",
    "germany": "DE",
    "сша": "US",
    "usa": "US",
    "united states": "US",
    "uk": "GB",
}
_CITIES = {"москва": "RU", "санкт-петербург": "RU", "спб": "RU", "moscow": "RU"}


def _geography(lines, verified_ru):
    evidence = []
    for line in lines:
        match = _GEO.fullmatch(line)
        if match:
            label, value = match[1].casefold(), match[2]
            kind = "HIRING" if "найм" in label or "hiring" in label else "WORKSITE"
        else:
            value, kind = line, "HIRING"
        value = value.casefold().strip(" .")
        remote = re.fullmatch(r"(?:remote|удал[её]нно|удал[её]нка)[ ,·|:—-]+(?:по |в )?(.+)", value)
        if remote and not match and _ROLE.search(value):
            continue
        if remote:
            value = remote[1]
            if value == "россии":
                value = "россия"
        if value in {"worldwide", "весь мир", "по всему миру"}:
            evidence.append(GeoEvidence(kind="WORLDWIDE", field="telegram.scope"))
            continue
        if not (match or remote) or value in {
            "remote",
            "удаленно",
            "удалённо",
            "удалёнка",
            "удаленка",
            "офис",
            "гибрид",
        }:
            continue
        value = re.sub(r"(?:,? | ?\()(?:remote|удал[её]нно|гибрид|офис)\)?$", "", value)
        codes = set()
        for part in re.split(r"[,/;]| и | and ", value):
            part = part.strip()
            code = _COUNTRIES.get(part)
            if not code and kind == "WORKSITE":
                code = _CITIES.get(part)
            if not code and part.upper() in ISO2:
                code = part.upper()
            if not code:
                return (GeoEvidence(kind="CONFLICT", field="telegram.location"),)
            codes.add(code)
        evidence.append(
            GeoEvidence(kind=kind, field="telegram.location", countries=tuple(sorted(codes)))
        )
    if any(e.kind == "WORLDWIDE" for e in evidence) and any(e.countries for e in evidence):
        return (GeoEvidence(kind="CONFLICT", field="telegram.location"),)
    if not evidence and verified_ru:
        evidence.append(GeoEvidence(kind="HIRING", field="telegram.scope", countries=("RU",)))
    return tuple(evidence)


def _field(value):
    if (
        not value
        or len(value) > 150
        or not value.isprintable()
        or re.search(r"@|://|\bt\.me/|\bwww\.|\d{7}", value, re.IGNORECASE)
    ):
        return None
    return value


def _job(text):
    if len(text) > 16384:
        return None
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    if not lines or _SKIP.search(" ".join(lines[:3])):
        return None
    # A tag cloud is not a title. Preserve the technology in “#Python developer”.
    cleaned = []
    for line in lines:
        line = re.sub(r"^[^\w.#]+", "", line)
        if re.fullmatch(r"(?:#\w+\s*)+", line):
            continue
        line = re.sub(r"^#(?:вакансия|vacancy)\b", "", line, flags=re.IGNORECASE)
        line = re.sub(r"\s+#\w+.*$", "", line.strip()).lstrip("#: —–-")
        if line and line.casefold() not in {"вакансия", "vacancy"}:
            cleaned.append(line)
    lines = cleaned
    positions = [m[1] for line in lines if (m := _POSITION.fullmatch(line))]
    if len(positions) > 1 or not lines:
        return None
    title = positions[0] if positions else lines[0]
    if not _field(title):
        return None
    if not positions and (
        not _ROLE.search(title) or _COMPANY.fullmatch(title) or _GEO.fullmatch(title)
    ):
        return None
    normalize_title(title)
    company = next((_field(m[1]) for line in lines if (m := _COMPANY.fullmatch(line))), None)
    return title, company, lines


def _channel(http, access, channel, previous, end, fetch, history):
    posts = {}
    before = None
    truncated = False
    for page in range(access.max_pages):
        reply = fetch(channel, before)
        preview = _Preview(channel)
        current = preview.parse(reply.content)
        if before and max(current) >= before:
            raise Fault("TELEGRAM_FORMAT")
        posts.update(current)
        before = preview.before
        oldest = min(current)
        if not before or oldest <= previous or current[oldest][0] <= http.clock() - history:
            break
        if before != oldest:
            raise Fault("TELEGRAM_FORMAT")
        if page + 1 == access.max_pages:
            truncated = True
    rows = []
    at = http.clock()
    for number, (published, text) in posts.items():
        if not at - history < published <= at:
            continue
        try:
            job = _job(text)
        except ValueError:
            continue
        if not job:
            continue
        title, company, lines = job
        market = classify(_geography(lines, access.verified_ru_hiring_scope))
        credit = f"https://t.me/{channel}"
        url = f"{credit}/{number}"
        until = min(end, published + history)
        rows.append(
            Observation(
                route=http.route,
                namespace=channel,
                source_key=str(number),
                job_title=title,
                company_name=company,
                job_market=market.markets,
                market_reason=market.reason,
                collected_at=at,
                published_at=published,
                valid_until=until,
                retain_until=until,
                source_url=url,
                application_url=url,
                attribution_url=credit,
            )
        )
    return rows, max(posts), page + 1, truncated


def read_telegram(http, cursor, access, *, check_access=None, history=DAILY_DIGEST):
    end = http.authorize(_FIELDS)
    checkpoint = json.loads(cursor) if cursor else {}
    completed = deque(maxlen=TELEGRAM_PER_MINUTE)

    def fetch(channel, before):
        # Pace this poll before the shared database budget rejects the next page.
        # Count failed requests too. The transport still enforces both quotas.
        if len(completed) == TELEGRAM_PER_MINUTE:
            wait = completed[0] + 60 - monotonic()
            if wait > 0:
                sleep(wait)
        if check_access:
            check_access()
        params = {"before": before} if before else None
        try:
            return http.get(f"https://t.me/s/{channel}", params=params)
        finally:
            completed.append(monotonic())

    rows, warnings = [], set()
    pages = 0
    truncated = False
    for index, channel in enumerate(access.channels, start=1):
        try:
            jobs, newest, count, limited = _channel(
                http, access, channel, checkpoint.get(channel, 0), end, fetch, history
            )
        except Fault as exc:
            if exc.code in {
                "POLICY_BLOCKED",
                "INVALID_CONFIG",
                "CONFIG_REQUIRED",
                "CONFIG_INVALID",
                "RESTART_REQUIRED",
                "ACCESS_EXPIRED",
            }:
                raise
            warnings.add(exc.code)
            warnings.add(f"TG_SKIPPED_{index}")
            if exc.code in {"RATE_LIMITED", "BUDGET_EXHAUSTED", "TIMEOUT"}:
                if not pages:
                    raise
                warnings.update(
                    f"TG_SKIPPED_{i}" for i in range(index + 1, len(access.channels) + 1)
                )
                break
            continue
        pages += count
        truncated |= limited
        checkpoint[channel] = max(newest, checkpoint.get(channel, 0))
        rows.extend(jobs)
    if not pages:
        raise Fault(min(w for w in warnings if not w.startswith("TG_SKIPPED_")))
    if check_access:
        check_access()
    now = http.clock()
    rows = [r for r in rows if now < r.valid_until]
    if not rows:
        warnings.add("NO_RECENT_POSTS")
    return Batch(
        tuple(rows),
        len(rows),
        0,
        0,
        pages,
        truncated,
        tuple(sorted(warnings)),
        tuple(http.attempts),
        cursor=json.dumps(checkpoint, sort_keys=True),
    )

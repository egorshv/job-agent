"""Local, explicitly enabled pilot settings. Files and validation details stay private."""

import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    field_validator,
    model_validator,
)

from search_engine.bootstrap import now
from search_engine.ports import MarketFilter
from search_engine.providers.catalog import CAREER_BOARDS
from search_engine.providers.telegram import TELEGRAM_PER_MINUTE, channel_name
from search_engine.transport.http import Fault

ACCESS = Path("/run/search-access")
MAX_LIVE_TERMS = 10
MAX_HIRIFY_TERMS = 3


@dataclass(frozen=True)
class Pilot:
    key: str
    name: str
    market: MarketFilter
    terms: tuple[str, ...]
    info: str
    selectable_market: bool = False


LIVE = {
    "P12": Pilot(
        "himalayas",
        "Himalayas",
        "INTERNATIONAL",
        ("Engineer",),
        f"В Himalayas отправятся до {MAX_LIVE_TERMS} поисковых фраз. "
        "Проверим до 12 карточек с первых страниц.",
    ),
    "ROK": Pilot(
        "remoteok",
        "Remote OK",
        "INTERNATIONAL",
        ("Engineer", "Developer", "Python"),
        "В Remote OK проверим последние вакансии из ленты. Поисковые фразы остаются на компьютере.",
        selectable_market=True,
    ),
    "P02": Pilot(
        "hirify",
        "Hirify",
        "ALL",
        ("Engineer",),
        f"Hirify получит до {MAX_HIRIFY_TERMS} фраз для поиска по названиям вакансий на карьерных сайтах.",
        selectable_market=True,
    ),
    "P14": Pilot(
        "remote-job",
        "Remote-job.ru",
        "RU",
        ("Python", "разработчик", "программист"),
        "Remote-job.ru охватывает часть каталога из XML-выгрузки.",
    ),
    "P03": Pilot(
        "hh",
        "HeadHunter",
        "RU",
        ("Python", "разработчик", "программист"),
        "Для HeadHunter проверим письма с меткой jobs/hh без изменения подписки.",
    ),
    "P04": Pilot(
        "geekjob",
        "GeekJob",
        "ALL",
        ("Python", "разработчик", "Engineer"),
        "Читаем каталог GeekJob отдельно от Telegram. Ищем по заголовкам на компьютере.",
        selectable_market=True,
    ),
    "P13": Pilot(
        "remocate",
        "Remocate",
        "INTERNATIONAL",
        ("Engineer", "Developer", "Python"),
        "Каталог или еженедельный дайджест по настройкам remocate.json. Фразы остаются на компьютере.",
        selectable_market=True,
    ),
    "TG": Pilot(
        "telegram",
        "Telegram",
        "RU",
        ("Python", "разработчик", "программист"),
        "В Telegram проверим публикации из настроенных публичных каналов.",
        selectable_market=True,
    ),
    **{
        pid: Pilot(
            board.name.lower(),
            board.name,
            "ALL",
            ("Engineer",),
            f"{board.name} проверит вакансии компаний из {board.name.lower()}.json. "
            "Поиск по заголовкам выполняется локально.",
            selectable_market=True,
        )
        for pid, board in CAREER_BOARDS.items()
    },
}


class SourceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    def revision(self):
        return "local-" + sha256(self.model_dump_json().encode()).hexdigest()[:20]


class ApprovedAccess(SourceSettings):
    approved_until: AwareDatetime
    basis: str = Field(min_length=1, max_length=250, pattern=r"\S", repr=False)

    @model_validator(mode="after")
    def validate_basis(self):
        if self.basis.strip() == "synthetic-v1":
            raise ValueError("Real authorization required")
        return self


class RemoteOKAccess(ApprovedAccess):
    """A single fixed public feed. No credentials or operator-provided URLs."""


class CareerAccess(SourceSettings):
    # Board identifiers are path segments, never URLs. Keep the original case for Ashby.
    boards: dict[str, str] = Field(min_length=1, max_length=8, repr=False)

    @field_validator("boards")
    @classmethod
    def validate_boards(cls, boards):
        if len({slug.lower() for slug in boards}) != len(boards):
            raise ValueError("Duplicate board")
        for slug, company in boards.items():
            if (
                not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", slug)
                or not company.strip()
                or not company.isprintable()
                or len(company) > 150
                or "://" in company
            ):
                raise ValueError("Invalid board or employer")
        return boards


class HirifyAccess(ApprovedAccess):
    api_key: SecretStr = Field(repr=False)
    verified_career_sites_only: bool
    # Group names are local. The actual filter codes come from the account's guide.
    sources: dict[Literal["Global", "Ru-global"], str] = Field(min_length=1)
    request_budget_path: str = Field(max_length=128, pattern=r"^[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*$")
    max_pages: int = Field(default=1, ge=1, le=3)

    @model_validator(mode="after")
    def validate_search(self):
        if not re.fullmatch(r"[!-~]{1,8192}", self.api_key.get_secret_value()):
            raise ValueError("Invalid API key")
        codes = {code.lower() for code in self.sources.values()}
        if not self.verified_career_sites_only or len(codes) != len(self.sources):
            raise ValueError("Verified career sites required")
        for code in codes:
            if (
                not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", code, re.ASCII)
                or code in {"all", "any", "tg", "sources"}
                or "telegram" in code
                or "hirify" in code
            ):
                raise ValueError("Invalid career site code")
        return self

    def revision(self):
        # SecretStr is redacted by model_dump_json. Never reuse another key's snapshot.
        value = super().revision() + self.api_key.get_secret_value()
        return "local-" + sha256(value.encode()).hexdigest()[:20]


class TelegramAccess(SourceSettings):
    channels: tuple[str, ...] = Field(min_length=1, max_length=2 * TELEGRAM_PER_MINUTE)
    max_pages: int = Field(default=1, ge=1, le=3)
    interval_minutes: int = Field(default=30, ge=15, le=1440)
    verified_ru_hiring_scope: bool = False

    @field_validator("channels")
    @classmethod
    def validate_channels(cls, values):
        names = tuple(channel_name(value) for value in values)
        if len(set(names)) != len(names):
            raise ValueError("Duplicate channel")
        return names

    @model_validator(mode="after")
    def validate_page_count(self):
        # The 75-second interactive read can span at most two minute windows.
        if len(self.channels) * self.max_pages > 2 * TELEGRAM_PER_MINUTE:
            raise ValueError("Too many Telegram pages for one search")
        return self


class FeedAccess(ApprovedAccess):
    verified_ru_hiring_scope: bool = False
    verified_full_snapshot: bool
    feed_url: SecretStr
    interval_hours: int = Field(ge=4, le=24)

    @model_validator(mode="after")
    def validate_feed(self):
        value = self.feed_url.get_secret_value()
        url = urlsplit(value)
        if (
            not self.verified_full_snapshot
            or url.scheme != "https"
            or url.netloc != "remote-job.ru"
            or url.fragment
            or not url.path
            or "\\" in value
            or not value.isprintable()
            or " " in value
        ):
            raise ValueError("Invalid origin")
        return self

    def revision(self):
        # Bind the checkpoint to a particular feed even if the URL is rotated.
        value = super().revision() + self.feed_url.get_secret_value()
        return "local-" + sha256(value.encode()).hexdigest()[:20]


class MailAccess(ApprovedAccess):
    verified_ru_hiring_scope: bool = False
    mailbox: str = Field(repr=False, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")
    sender: str = Field(
        repr=False, max_length=254, pattern=r"^[a-zA-Z0-9._+-]+@(?:[a-z0-9-]+\.)*hh\.ru$"
    )
    subscription_revision: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    verified_mail_filter: bool

    @model_validator(mode="after")
    def validate_subscription(self):
        if not self.verified_mail_filter or not self.verified_ru_hiring_scope:
            raise ValueError("Verified sender and RU hiring scope required")
        return self


class GeekJobCatalog(ApprovedAccess):
    max_pages: int = Field(default=1, ge=1, le=5)


class RemocateCatalog(ApprovedAccess):
    channel: Literal["HTML"]
    category: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    max_pages: int = Field(default=2, ge=1, le=5)


class RemocateMail(ApprovedAccess):
    channel: Literal["EMAIL"]
    mailbox: str = Field(repr=False, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")
    sender: str = Field(
        repr=False, max_length=254, pattern=r"^[a-zA-Z0-9._+-]+@(?:[a-z0-9-]+\.)*remocate\.app$"
    )
    subscription_revision: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    verified_mail_filter: bool

    @field_validator("verified_mail_filter")
    @classmethod
    def validate_filter(cls, value):
        if not value:
            raise ValueError("Verified sender required")
        return value


_CONFIGS = {
    "ROK": TypeAdapter(RemoteOKAccess),
    "P02": TypeAdapter(HirifyAccess),
    "P14": TypeAdapter(FeedAccess),
    "P03": TypeAdapter(MailAccess),
    "P04": TypeAdapter(GeekJobCatalog),
    "P13": TypeAdapter(RemocateCatalog | RemocateMail),
    "TG": TypeAdapter(TelegramAccess),
    **{pid: TypeAdapter(CareerAccess) for pid in CAREER_BOARDS},
}


def token():
    try:
        value = (ACCESS / "gmail.token").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[!-~]{1,8192}", value):
            raise ValueError
        return value
    except (OSError, ValueError):
        raise Fault("GMAIL_TOKEN_REQUIRED") from None


def configured(pid):
    if pid == "P12":
        return None
    try:
        raw = (ACCESS / (LIVE[pid].key + ".json")).read_bytes()
        access = _CONFIGS[pid].validate_json(raw)
    except FileNotFoundError:
        raise Fault("CONFIG_REQUIRED") from None
    except (OSError, ValueError):
        raise Fault("CONFIG_INVALID") from None
    if isinstance(access, ApprovedAccess) and access.approved_until <= now():
        raise Fault("ACCESS_EXPIRED")
    return access


def service_key(pid):
    return "live" if pid == "P12" else f"live_{pid.lower()}"


def readiness(services, pid):
    if pid == "P12":
        return None
    try:
        access = configured(pid)
        service = services.get(service_key(pid))
        if not service or service.ingestion.permits.route.policy_revision != access.revision():
            return "RESTART_REQUIRED"
        if service.ingestion.permits.grants[0].end <= now():
            return "RESTART_REQUIRED"
        if isinstance(access, (MailAccess, RemocateMail)):
            token()
    except Fault as exc:
        return exc.code
    return None


def _info(services, pid, spec):
    service = services.get(service_key(pid))
    if pid == "P13" and service:
        if service.ingestion.permits.route.channel == "EMAIL":
            return "Еженедельный дайджест Remocate за 7 дней из метки jobs/remocate в Gmail. Поиск по заголовкам выполняется локально."
        return "Каталог Remocate. Поиск по заголовкам выполняется локально. Удалённая работа сама по себе не определяет рынок найма."
    return spec.info


def describe(services):
    return {
        pid: {
            "name": spec.name,
            "market": spec.market,
            "title_keywords": spec.terms,
            "info": _info(services, pid, spec),
            "selectable_market": spec.selectable_market,
            "channel": services[service_key(pid)].ingestion.permits.route.channel
            if pid == "P13" and service_key(pid) in services
            else None,
            "config_file": spec.key + ".json" if pid != "P12" else None,
            "issue": readiness(services, pid),
            "minutes": int(services[service_key(pid)].ingestion.interval.total_seconds() / 60)
            if service_key(pid) in services
            else None,
        }
        for pid, spec in LIVE.items()
    }

"""The deployment controls the mode. The API only edits search criteria."""

import os
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Runtime(Contract):
    mode: Literal["demo", "dry_run"] = "dry_run"

    @classmethod
    def load(cls):
        return cls(mode=os.getenv("JOB_AGENT_MODE", "dry_run"))


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Market = Literal["ru", "international"]


class Salary(Contract):
    minimum: int = Field(default=0, ge=0)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    period: Literal["month", "year"] = "month"
    basis: Literal["gross", "net"] = "gross"
    undisclosed: Literal["review"] = "review"
    overlapping_range: Literal["review"] = "review"


class Source(Contract):
    enabled: bool = True


class Mailbox(Source):
    mailbox_label: Name


class Sources(Contract):
    hh_notifications: Mailbox = Mailbox(mailbox_label="INBOX")
    habr_notifications: Mailbox = Mailbox(mailbox_label="INBOX")
    himalayas: Source = Source()
    telegram_external_links: Source = Source()
    publisher_feeds: list[Annotated[str, StringConstraints(pattern=r"^[a-z0-9_-]{1,32}$")]] = [
        "wwr"
    ]
    employer_boards: list[Name] = []


class Submission(Contract):
    enabled: bool = False
    approved_boards: list[Name] = []
    max_per_day: int = Field(default=3, ge=1)
    max_per_employer_per_day: int = Field(default=1, ge=1)
    blocked_employers: list[Name] = []
    allow_aggregator_submit: Literal[False] = False
    allow_email_apply: Literal[False] = False

    @model_validator(mode="after")
    def check_policy(self):
        if self.enabled and not self.approved_boards:
            raise ValueError("Enabling submission requires approved boards")
        if self.enabled:
            raise ValueError("Live submission is unavailable in this build")
        if self.max_per_employer_per_day > self.max_per_day:
            raise ValueError("Employer limit exceeds the daily limit")
        return self


class Report(Contract):
    local_time: Literal["09:00"] = "09:00"
    recipient_env: Literal["JOB_AGENT_OWNER_EMAIL"] = "JOB_AGENT_OWNER_EMAIL"
    delivery_enabled: bool = False


class Criteria(Contract):
    timezone: Literal["Europe/Moscow"] = "Europe/Moscow"
    markets: list[Market] = Field(default=["ru", "international"], min_length=1)
    roles: list[Name] = Field(default=["python"], min_length=1)
    required_skills: list[Name] = []
    excluded_roles: list[Name] = []
    queries: dict[Literal["en", "ru"], list[Name]] = {}
    remote_only: bool = True
    work_from_country: str = Field(default="RU", pattern=r"^[A-Z]{2}$")
    salary: Salary = Salary()
    sources: Sources = Sources()
    submission: Submission = Submission()
    report: Report = Report()


class ProfileInput(Criteria):
    version: int | None = Field(default=None, ge=0)
    mode: Literal["demo", "dry_run"] | None = None


class Profile(Criteria):
    version: int
    mode: Literal["demo", "dry_run"]


class Connections(Contract):
    """Server-only configuration. Never serialize these fields in API responses."""

    owner: str = ""
    imap_host: str = "imap.gmail.com"
    imap_port: int = Field(993, ge=1, le=65535)
    imap_user: str = ""
    imap_password: str = Field("", repr=False)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = Field(465, ge=1, le=65535)
    smtp_security: Literal["ssl", "starttls"] = "ssl"
    smtp_user: str = ""
    smtp_password: str = Field("", repr=False)
    feeds: dict[str, str] = {}
    interval_minutes: int = Field(60, ge=15, le=1440)

    @property
    def can_send(self):
        return bool(self.owner and self.smtp_user and self.smtp_password and self.smtp_host)

    @property
    def can_read(self):
        return bool(self.imap_user and self.imap_password and self.imap_host)

    @classmethod
    def load(cls):
        import json
        import re
        from urllib.parse import urlsplit

        get = os.getenv
        owner = get("JOB_AGENT_OWNER_EMAIL", "").strip()
        sender = get("JOB_AGENT_SMTP_USER", "").strip() or owner
        for address in (owner, sender):
            if (
                len(address) > 200
                or address
                and not re.fullmatch(r"[a-zA-Z0-9_.+%-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,}", address)
            ):
                raise ValueError("Configure a single valid email address")
        feeds = {"wwr": "https://weworkremotely.com/remote-jobs.rss"}
        # Feed URLs are deployment configuration, never taken from email or client requests.
        feeds.update(json.loads(get("JOB_AGENT_RSS_FEEDS") or "{}"))
        for alias, url in feeds.items():
            parts = urlsplit(url)
            if (
                not re.fullmatch("[a-z0-9_-]{1,32}", alias)
                or parts.scheme != "https"
                or not parts.hostname
                or parts.username is not None
                or parts.port not in (None, 443)
            ):
                raise ValueError("Use a named HTTPS feed")
        gmail = get("JOB_AGENT_GMAIL_APP_PASSWORD", "").replace(" ", "")
        imap_host = get("JOB_AGENT_IMAP_HOST") or "imap.gmail.com"
        smtp_host = get("JOB_AGENT_SMTP_HOST") or "smtp.gmail.com"
        return cls(
            owner=owner,
            imap_host=imap_host,
            smtp_host=smtp_host,
            imap_user=get("JOB_AGENT_IMAP_USER") or owner,
            smtp_user=sender,
            imap_password=get("JOB_AGENT_IMAP_PASSWORD")
            or (gmail if imap_host == "imap.gmail.com" else ""),
            smtp_password=get("JOB_AGENT_SMTP_PASSWORD")
            or (gmail if smtp_host == "smtp.gmail.com" else ""),
            smtp_security=get("JOB_AGENT_SMTP_SECURITY") or "ssl",
            imap_port=int(get("JOB_AGENT_IMAP_PORT") or 993),
            smtp_port=int(get("JOB_AGENT_SMTP_PORT") or 465),
            interval_minutes=int(get("JOB_AGENT_INTERVAL_MINUTES") or 60),
            feeds=feeds,
        )

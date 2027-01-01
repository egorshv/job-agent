"""Static, non-executable provider capabilities from ADRs 8–12.

No URLs, account identifiers, policies or credentials. Fallback descriptions
never authorize a switch. The local stand can use its own opt-in manifest.
"""

from typing import Literal

from search_engine.ports import Channel, Provider, Record

type Capability = Literal["SEARCH", "FEED", "MAIL", "PUSH"]
type Readiness = Literal[
    "MANUAL_ONLY",
    "REQUIRES_SUBSCRIPTION",
    "REQUIRES_MANUAL_CONFIGURATION",
    "READY_FOR_IMPLEMENTATION",
    "REQUIRES_PERMISSION",
    "REQUIRES_POC",
]


class Endpoint(Record):
    channel: Channel
    capability: Capability
    quota_group: str


class Manifest(Record):
    provider_id: Provider
    name: str
    readiness: Readiness
    endpoints: tuple[Endpoint, ...] = ()
    fallback: str
    limitation: str
    revision: str = "1.0"


def _manual(provider: Provider, name: str) -> Manifest:
    return Manifest(
        provider_id=provider,
        name=name,
        readiness="MANUAL_ONLY",
        fallback="MANUAL_REVIEW_ONLY",
        limitation="TELEGRAM_PROHIBITED",
    )


LOCAL_GEEKJOB = Manifest(
    provider_id="P04",
    name="GeekJob",
    readiness="REQUIRES_PERMISSION",
    endpoints=(Endpoint(channel="HTML", capability="FEED", quota_group="geekjob"),),
    fallback="MANUAL_REVIEW_ONLY",
    limitation="BOUNDED_CATALOG",
)

LOCAL_TELEGRAM = Manifest(
    provider_id="TG",
    name="Telegram",
    readiness="REQUIRES_PERMISSION",
    endpoints=(Endpoint(channel="HTML", capability="FEED", quota_group="telegram"),),
    fallback="MANUAL_REVIEW_ONLY",
    limitation="PUBLIC_PREVIEW_ONLY",
)

LOCAL_REMOTEOK = Manifest(
    provider_id="ROK",
    name="Remote OK",
    readiness="REQUIRES_PERMISSION",
    endpoints=(Endpoint(channel="REST", capability="FEED", quota_group="remoteok"),),
    fallback="MANUAL_REVIEW_ONLY",
    limitation="RECENT_LISTINGS_ONLY",
)

CAREER_BOARDS: dict[str, Manifest] = {
    provider: Manifest(
        provider_id=provider,
        name=name,
        readiness="REQUIRES_MANUAL_CONFIGURATION",
        endpoints=(Endpoint(channel="REST", capability="FEED", quota_group=name.lower()),),
        fallback="MANUAL_REVIEW_ONLY",
        limitation="CONFIGURED_BOARDS_ONLY",
    )
    for provider, name in (("P16", "Greenhouse"), ("P17", "Lever"), ("P18", "Ashby"))
}

MAIL = Endpoint(channel="EMAIL", capability="MAIL", quota_group="gmail")
CATALOG = (
    _manual("P01", "getmatch"),
    Manifest(
        provider_id="P02",
        name="Hirify",
        readiness="REQUIRES_SUBSCRIPTION",
        endpoints=(
            Endpoint(channel="REST", capability="SEARCH", quota_group="hirify"),
            Endpoint(channel="WEBHOOK", capability="PUSH", quota_group="hirify"),
        ),
        fallback="WEBHOOK_TO_REST_RECONCILIATION",
        limitation="ORIGIN_ISOLATION_REQUIRED",
    ),
    Manifest(
        provider_id="P03",
        name="HeadHunter",
        readiness="REQUIRES_MANUAL_CONFIGURATION",
        endpoints=(MAIL,),
        fallback="MANUAL_REVIEW_ONLY",
        limitation="SUBSCRIPTION_AND_TEMPLATE",
    ),
    _manual("P04", "GeekJob"),
    _manual("P05", "Python Jobs"),
    Manifest(
        provider_id="P06",
        name="LinkedIn",
        readiness="REQUIRES_MANUAL_CONFIGURATION",
        endpoints=(MAIL,),
        fallback="MANUAL_REVIEW_ONLY",
        limitation="SUBSCRIPTION_AND_TEMPLATE",
    ),
    _manual("P07", "Хабр Карьера"),
    _manual("P08", "Finder"),
    _manual("P09", "Python Job"),
    _manual("P10", "IT Jobs"),
    _manual("P11", "Python Proglib"),
    Manifest(
        provider_id="P12",
        name="Himalayas",
        readiness="READY_FOR_IMPLEMENTATION",
        endpoints=(
            Endpoint(channel="REST", capability="SEARCH", quota_group="himalayas"),
            Endpoint(channel="RSS", capability="FEED", quota_group="himalayas"),
        ),
        fallback="SEARCH_TO_BROWSE_THEN_SEPARATELY_AUTHORIZED_RSS",
        limitation="REMOTE_ONLY_RSS_LAST_100",
    ),
    Manifest(
        provider_id="P13",
        name="Remocate",
        readiness="REQUIRES_PERMISSION",
        endpoints=(Endpoint(channel="HTML", capability="FEED", quota_group="remocate"), MAIL),
        fallback="PRECONFIGURED_WEEKLY_DIGEST",
        limitation="DIGEST_IS_PARTIAL",
    ),
    Manifest(
        provider_id="P14",
        name="Remote-job.ru",
        readiness="REQUIRES_PERMISSION",
        endpoints=(Endpoint(channel="XML", capability="FEED", quota_group="remote-job"),),
        fallback="MANUAL_REVIEW_ONLY",
        limitation="FEED_SCOPE_UNVERIFIED",
    ),
    Manifest(
        provider_id="P15",
        name="Т-Банк IT",
        readiness="REQUIRES_POC",
        endpoints=(
            Endpoint(channel="HTML", capability="FEED", quota_group="tbank"),
            Endpoint(channel="BROWSER", capability="FEED", quota_group="tbank"),
        ),
        fallback="P03_EMPLOYER_78638",
        limitation="MIRROR_IS_PARTIAL",
    ),
)

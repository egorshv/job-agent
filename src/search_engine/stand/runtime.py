"""Private, disposable workstation. No production credentials, subscription or delivery."""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa

from search_engine.bootstrap import Service, now
from search_engine.bootstrap.access import Credentials
from search_engine.bootstrap.himalayas import LiveSearch
from search_engine.bootstrap.permits import Permits
from search_engine.bootstrap.scheduled import ScheduledRead
from search_engine.domain.freshness import DAILY_DIGEST, WEEKLY_DIGEST
from search_engine.policy import BASE_FIELDS, Grant, Policy
from search_engine.ports import Observation, Route
from search_engine.providers import Registry, geekjob
from search_engine.providers.career_boards import BOARD_INTERVAL, read_boards
from search_engine.providers.career_boards import FIELDS as BOARD_FIELDS
from search_engine.providers.catalog import CAREER_BOARDS
from search_engine.providers.himalayas import FIELDS as HIMALAYAS_FIELDS
from search_engine.providers.hirify import FIELDS as HIRIFY_FIELDS
from search_engine.providers.hirify import Hirify
from search_engine.providers.local_jobs import read_feed, read_mail
from search_engine.providers.remocate import FIELDS as REMOCATE_FIELDS
from search_engine.providers.remocate import read_catalog
from search_engine.providers.telegram import TELEGRAM_PER_MINUTE, read_telegram
from search_engine.stand.sources import (
    LIVE,
    CareerAccess,
    FeedAccess,
    GeekJobCatalog,
    HirifyAccess,
    MailAccess,
    RemocateCatalog,
    RemocateMail,
    TelegramAccess,
    configured,
    service_key,
    token,
)
from search_engine.storage import migrate
from search_engine.storage.ingest import seed
from search_engine.storage.lifecycle import purge
from search_engine.transport.http import Fault

DATABASE = "postgresql+psycopg://postgres@/search_local?host=/var/run/postgresql"
CASES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/job-search-engine/contracts/cases.json").read_text(
        encoding="utf-8"
    )
)
SOURCES = {"P12": "Himalayas", "P02": "Hirify", "P03": "HeadHunter", "P14": "Remote-job.ru"}
DEMO_AGES_HOURS = (6, 30, 72, 144, 192)
ROUTES = {
    p: Route(provider_id=p, channel=c, policy_revision="synthetic-v1")
    for p, c in {"P12": "REST", "P02": "REST", "P03": "EMAIL", "P14": "XML"}.items()
}
COMPANIES = (
    "Каскад",
    "Север",
    "Northstar",
    "Orbit Labs",
    "Forma AI",
    "Lumen",
    "Aspect",
    "Маяк",
    "Forma",
    "Орион",
    "Спектр",
    "Tandem",
    "Точка",
    "Vertex",
    "Layers",
    "Контур",
)


def demo_service(db):
    at = now()
    policy = Policy.synthetic("demo", ROUTES.values(), at)
    rows = [
        Observation(
            route=ROUTES[provider],
            source_key=key,
            job_id=uuid5(NAMESPACE_URL, "https://example.org/jobs/" + job),
            identity_keys=(("ats:synthetic", job),),
            job_title=title,
            company_name=COMPANIES[int(job[1:]) - 1],
            job_market=tuple(markets),
            market_reason="EXPLICIT_HIRING_COUNTRY" if markets else "NO_EVIDENCE",
            published_at=at - timedelta(hours=DEMO_AGES_HOURS[index % len(DEMO_AGES_HOURS)]),
            collected_at=at,
            valid_until=at + timedelta(days=365) if fresh == "FRESH" else at,
            retain_until=at + timedelta(days=365),
        )
        for index, (key, job, provider, markets, title, fresh) in enumerate(CASES["corpus"])
    ]
    seed(db, "demo", rows, at, policy)
    return Service(
        db, credentials=Credentials({}), registry=Registry.synthetic(ROUTES.values()), policy=policy
    )


@dataclass(frozen=True)
class LocalLimits:
    route: Route
    grants: tuple[Grant, ...]
    per_minute: int
    per_day: int


class _BoardSession(Service):
    def _execute(self, row, lease, started):
        # A persistent queue can outlive the operator's explicit search session.
        if row.created_at < self.ingestion.permits.grants[0].start:
            raise PermissionError
        super()._execute(row, lease, started)


def live_service(db, *, provider="P12", transport=None, access=None):
    at = now()
    if provider != "P12" and access is None:
        access = configured(provider)
    if not (
        (provider == "P12" and access is None)
        or (provider == "P02" and isinstance(access, HirifyAccess))
        or (provider == "P14" and isinstance(access, FeedAccess))
        or (provider == "P03" and isinstance(access, MailAccess))
        or (provider == "P04" and isinstance(access, GeekJobCatalog))
        or (provider == "P13" and isinstance(access, (RemocateCatalog, RemocateMail)))
        or (provider == "TG" and isinstance(access, TelegramAccess))
        or (provider in CAREER_BOARDS and isinstance(access, CareerAccess))
    ):
        raise Fault("CONFIG_INVALID")
    if provider == "P13":
        channel = access.channel
    elif provider in ("P04", "TG"):
        channel = "HTML"
    elif provider in CAREER_BOARDS:
        channel = "REST"
    else:
        channel = ROUTES[provider].channel
    route = Route(
        provider_id=provider,
        channel=channel,
        policy_revision=access.revision() if access else "local-public-v2",
    )
    end = at + timedelta(days=1)
    if provider == "TG":
        basis = "Locally configured public Telegram previews, on-demand search"
    elif provider in CAREER_BOARDS:
        basis = "Operator-selected public career boards, on-demand local search"
    elif provider == "P12":
        basis = "Himalayas §113, private local search in tmpfs"
    else:
        basis = access.basis
        end = min(end, access.approved_until)
    if provider == "P12":
        fields = HIMALAYAS_FIELDS
    elif provider == "P02":
        fields = HIRIFY_FIELDS
    elif provider == "P04":
        fields = geekjob.FIELDS
    elif provider == "P13":
        fields = REMOCATE_FIELDS
    elif provider in CAREER_BOARDS:
        fields = BOARD_FIELDS
    else:
        fields = {"source_url", "company_name", "application_url", "attribution_url"}
    grants = tuple(
        Grant(
            owner="live",
            route=route,
            operation=op,
            operator="local",
            territory="local",
            purpose="LOCAL_SEARCH",
            basis=basis,
            verdict="ALLOW",
            start=at,
            end=end,
            fields=BASE_FIELDS | fields,
        )
        for op in ("fetch", "process", "store", "search")
    )
    if provider == "P12":
        permits = Permits(
            operator="local", territory="local", pages=1, per_minute=30, per_day=300, grants=grants
        )
        ingestion = LiveSearch(db, permits, now, transport=transport, interactive=True)
    else:

        def check_access():
            if configured(provider).revision() != route.policy_revision:
                raise Fault("RESTART_REQUIRED")

        if provider == "P02":
            limits = LocalLimits(route, grants, 12, 120)
            interval = timedelta(hours=4)
            hirify = Hirify(access, check_access)
        elif provider == "P14":
            limits = LocalLimits(route, grants, 1, 6)
            interval = timedelta(hours=access.interval_hours)
        elif provider == "TG":
            limits = LocalLimits(route, grants, TELEGRAM_PER_MINUTE, 600)
            interval = timedelta(minutes=access.interval_minutes)
        elif provider in CAREER_BOARDS:
            # Eight boards, up to three pages each, six refreshes a day.
            limits = LocalLimits(route, grants, 24, 144)
            interval = BOARD_INTERVAL
        elif isinstance(access, (GeekJobCatalog, RemocateCatalog)):
            limits = LocalLimits(route, grants, access.max_pages, 2 * access.max_pages)
            interval = timedelta(hours=12)
        else:
            # Reserve at most 6,000 Gmail units/minute across the two isolated readers.
            limits = LocalLimits(route, grants, 1000 if provider == "P13" else 5000, 60000)
            interval = timedelta(minutes=15)

        def read(http, cursor_or_phrases, fetch_scope):
            # A queued job must not use credentials from a changed configuration.
            if provider == "P02":
                return hirify.search(http, cursor_or_phrases)
            check_access()
            cursor = cursor_or_phrases
            if provider == "P14":
                return read_feed(http, cursor, access)
            if provider in CAREER_BOARDS:
                return read_boards(http, access, check_access=check_access)
            if provider == "P04":
                return geekjob.read_catalog(http, access, check_access=check_access)
            history = WEEKLY_DIGEST if fetch_scope == "week" else DAILY_DIGEST
            if provider == "TG":
                return read_telegram(
                    http, cursor, access, check_access=check_access, history=history
                )
            if isinstance(access, RemocateCatalog):
                return read_catalog(http, access, check_access=check_access)
            credential = token()

            def check_mail_access():
                check_access()
                if token() != credential:
                    raise Fault("GMAIL_TOKEN_REQUIRED")

            return read_mail(
                http, cursor, access, credential, check_access=check_mail_access, history=history
            )

        ingestion = ScheduledRead(
            db,
            limits,
            now,
            read=read,
            interval=interval,
            transport=transport,
            feed=provider != "P02",
        )
    service_type = _BoardSession if provider in CAREER_BOARDS else Service
    return service_type(
        db,
        credentials=Credentials({}),
        registry=Registry.local_pilot(route),
        policy=Policy(grants),
        ingestion=ingestion,
    )


def worker(service, owner, stop):
    clean_at = 0
    while not stop.is_set():
        if monotonic() >= clean_at:
            with service.db.begin() as conn:
                purge(conn, owner, service.clock())
            clean_at = monotonic() + 60
        if not service.work_once():
            stop.wait(0.25)


def board_schemas(admin):
    # Restrict discovery to stand-managed board schemas containing observations.
    query = sa.text(
        "SELECT schemaname FROM pg_catalog.pg_tables "
        "WHERE tablename = 'observation' "
        "AND schemaname ~ '^live_p1[678]_local_[0-9a-f]{20}$'"
    )
    with admin.connect() as conn:
        return set(conn.scalars(query))


def purge_inactive_boards(admin, active_schemas):
    # Retired profiles have no worker. Expire their data without polling or
    # dropping the schedules that protect against a premature retry.
    inactive = board_schemas(admin) - active_schemas
    for schema in inactive:
        with admin.begin() as conn:
            conn.execute(sa.select(sa.func.set_config("search_path", schema, True)))
            purge(conn, "live", now())
    return bool(inactive)


def _clean_inactive_boards(admin, active_schemas, stop):
    while not stop.wait(60):
        purge_inactive_boards(admin, active_schemas)


@contextmanager
def start():
    # Separate schemas also isolate claim() and the database-backed request budget.
    admin = sa.create_engine(DATABASE)
    engines, threads, services = [], [], {}
    active_schemas = set()
    stop = Event()
    try:
        for provider in (None, *LIVE):
            name = service_key(provider) if provider else "demo"
            owner = "live" if provider else "demo"
            try:
                access = configured(provider) if provider else None
            except Fault:
                continue  # settings reports the reason without exposing input
            schema = name + "_" + access.revision().replace("-", "_") if access else name
            with admin.begin() as conn:
                conn.execute(sa.schema.CreateSchema(schema, if_not_exists=True))
            engine = sa.create_engine(
                DATABASE,
                connect_args={"options": "-csearch_path=" + schema},
                hide_parameters=True,
                pool_pre_ping=True,
            )
            engines.append(engine)
            migrate(engine)
            active_schemas.add(schema)
            services[name] = (
                live_service(engine, provider=provider, access=access)
                if provider
                else demo_service(engine)
            )
            thread = Thread(target=worker, args=(services[name], owner, stop), daemon=True)
            threads.append(thread)
            thread.start()
        if purge_inactive_boards(admin, active_schemas):
            cleaner = Thread(
                target=_clean_inactive_boards, args=(admin, active_schemas, stop), daemon=True
            )
            threads.append(cleaner)
            cleaner.start()
        yield services, threads
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=2)
        for engine in [*engines, admin]:
            engine.dispose()

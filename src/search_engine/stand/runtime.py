"""Private, disposable workstation. No production credentials, subscription or delivery."""

import json
from contextlib import contextmanager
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
from search_engine.policy import BASE_FIELDS, Grant, Policy
from search_engine.ports import Observation, Route
from search_engine.providers import Registry
from search_engine.storage import migrate
from search_engine.storage.ingest import seed
from search_engine.storage.lifecycle import purge

DATABASE = "postgresql+psycopg://postgres@/search_local?host=/var/run/postgresql"
CASES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/job-search-engine/contracts/cases.json").read_text(
        encoding="utf-8"
    )
)
SOURCES = {"P12": "Himalayas", "P02": "Hirify", "P03": "HeadHunter", "P14": "Remote-job.ru"}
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
            collected_at=at,
            valid_until=at + timedelta(days=365) if fresh == "FRESH" else at,
            retain_until=at + timedelta(days=365),
        )
        for key, job, provider, markets, title, fresh in CASES["corpus"]
    ]
    seed(db, "demo", rows, at, policy)
    return Service(
        db, credentials=Credentials({}), registry=Registry.synthetic(ROUTES.values()), policy=policy
    )


def live_service(db, *, transport=None):
    # Only this disposable, same-operator UI uses the public API. Deliberately
    # omit deliver, descriptions, account credentials and production registries.
    at = now()
    route = Route(provider_id="P12", channel="REST", policy_revision="local-public-v1")
    permits = Permits(
        operator="local",
        territory="local",
        pages=1,
        per_minute=30,
        per_day=300,
        grants=tuple(
            Grant(
                owner="live",
                route=route,
                operation=op,
                operator="local",
                territory="local",
                purpose="LOCAL_SEARCH",
                basis="Himalayas §113, private local search in tmpfs",
                verdict="ALLOW",
                start=at,
                end=at + timedelta(days=1),
                fields=BASE_FIELDS
                | {"source_url", "company_name", "application_url", "attribution_url"},
            )
            for op in ("fetch", "process", "store", "search")
        ),
    )
    return Service(
        db,
        credentials=Credentials({}),
        registry=Registry.authorized(route),
        policy=permits.policy(),
        ingestion=LiveSearch(db, permits, now, transport=transport, interactive=True),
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


@contextmanager
def start():
    # Separate schemas also isolate claim() and the database-backed request budget.
    admin = sa.create_engine(DATABASE)
    engines, threads, services = [], [], {}
    stop = Event()
    try:
        for name, factory in (("demo", demo_service), ("live", live_service)):
            with admin.begin() as conn:
                conn.execute(sa.schema.CreateSchema(name, if_not_exists=True))
            engine = sa.create_engine(
                DATABASE,
                connect_args={"options": "-csearch_path=" + name},
                hide_parameters=True,
                pool_pre_ping=True,
            )
            engines.append(engine)
            migrate(engine)
            services[name] = factory(engine)
            thread = Thread(target=worker, args=(services[name], name, stop), daemon=True)
            threads.append(thread)
            thread.start()
        yield services, threads
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=2)
        for engine in [*engines, admin]:
            engine.dispose()

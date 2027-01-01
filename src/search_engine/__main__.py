"""Standalone CLI. Use the same image for the HTTP process and background worker."""

import argparse
import logging
import os
import signal
from threading import Event
from time import monotonic

import uvicorn
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from search_engine.api import create_app
from search_engine.bootstrap import Service, now
from search_engine.bootstrap.access import Credentials
from search_engine.bootstrap.environment import settings
from search_engine.bootstrap.himalayas import LiveSearch
from search_engine.bootstrap.permits import load_permits
from search_engine.policy.audit import PostgresAudit
from search_engine.providers import Registry
from search_engine.storage.lifecycle import purge
from search_engine.storage.tables import app_user
from search_engine.worker.queue import LeaseLost

logger = logging.getLogger(__name__)


def configure(env, *, worker=False):
    cfg = settings(env)
    engine = create_engine(cfg["SEARCH_DATABASE_URL"], hide_parameters=True, pool_pre_ping=True)
    permits = load_permits(cfg)
    options = {}
    if permits:
        owner = permits.grants[0].owner
        audit = PostgresAudit(
            create_engine(cfg["SEARCH_DATABASE_URL"], hide_parameters=True), owner
        )
        options.update(registry=Registry.authorized(permits.route), policy=permits.policy(audit))
        if worker:
            options.update(
                ingestion=LiveSearch(engine, permits, now, cfg.get("HIMALAYAS_API_KEY") or None)
            )
    auth = None if worker else Credentials.from_env(cfg)
    secret = cfg.get("SEARCH_CURSOR_SECRET") or None
    return Service(
        engine, credentials=auth, cursor_secret=secret.encode() if secret else None, **options
    )


def worker_loop(service, owner):
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    next_purge = 0
    while not stop.is_set():
        try:
            if monotonic() >= next_purge:
                # Keep the configured ingestion owner even before the first login or search.
                with service.db.connect() as conn:
                    owners = set(conn.scalars(select(app_user.c.owner))) | {owner}
                for current in sorted(owners):
                    if stop.is_set():
                        break
                    with service.db.begin() as conn:
                        purge(conn, current, service.clock())
                next_purge = monotonic() + 60
            if not service.work_once():
                stop.wait(0.1)
        except LeaseLost:
            logger.warning("LEASE_LOST")
        except SQLAlchemyError:
            logger.error("DATABASE_UNAVAILABLE")
            stop.wait(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("api", "worker"))
    args = parser.parse_args()
    service = configure(os.environ, worker=args.role == "worker")
    try:
        if args.role == "api":
            uvicorn.run(
                create_app(service),
                host=os.getenv("SEARCH_HOST", "127.0.0.1"),
                port=int(os.getenv("SEARCH_PORT", "8000")),
                access_log=False,
                proxy_headers=False,
            )
        else:
            worker_loop(service, os.getenv("SEARCH_OWNER", "local"))
    finally:
        service.db.dispose()


if __name__ == "__main__":
    main()

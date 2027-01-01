"""Reproducible local POST-to-ready probe. No network services except loopback PostgreSQL.

Set SEARCH_TEST_DATABASE_URL for a disposable se_test_* database and run
uv run --frozen python tests/performance/bench.py [--requests 5] [--timeout 30]
The default measures 100 requests after one warm-up. Smaller runs are diagnostic.
The exit status is nonzero if errors occur or the inclusive p95 exceeds two seconds.
"""

import argparse
import asyncio
import json
import math
import os
import platform
import resource
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_bytes, token_urlsafe
from threading import Event, Lock
from time import perf_counter
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa

from search_engine.api import create_app
from search_engine.bootstrap import Service
from search_engine.bootstrap.access import Credentials, set_password
from search_engine.policy import Policy
from search_engine.ports import Observation, Route
from search_engine.providers import Registry
from search_engine.providers.synthetic import SyntheticIngestion
from search_engine.storage import migrate
from search_engine.storage.ingest import seed

SIZE = 10_000
CLIENTS = 5
OWNER = "bench"
POLL = 0.02
PATH = "/v1/search-runs"
QUERY = {"market": "RU", "title_keywords": ["Backend Engineer"], "exclude_keywords": ["Junior"]}
ROUTES = (
    Route(provider_id="P03", channel="EMAIL", policy_revision="synthetic-v1"),
    Route(provider_id="P14", channel="XML", policy_revision="synthetic-v1"),
)


class TimedService(Service):
    """Record stage boundaries without modifying queue, matching or storage semantics."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.marks = {}
        self.lock = Lock()

    def _update(self, lease, status):
        super()._update(lease, status)
        with self.lock:
            self.marks.setdefault(UUID(lease.payload["id"]), {})[status] = datetime.now(UTC)


@contextmanager
def database():
    dsn = sa.make_url(os.environ["SEARCH_TEST_DATABASE_URL"])
    if (
        dsn.drivername != "postgresql+psycopg"
        or dsn.host not in ("127.0.0.1", "::1")
        or not (dsn.database or "").startswith("se_test_")
        or dsn.query
    ):
        raise ValueError("Dedicated local PostgreSQL required")
    schema = "bench_" + uuid4().hex
    admin = sa.create_engine(dsn, hide_parameters=True)
    with admin.begin() as conn:
        conn.execute(sa.schema.CreateSchema(schema))
    engine = sa.create_engine(
        dsn,
        hide_parameters=True,
        pool_size=12,
        connect_args={
            "options": f"-csearch_path={schema} -cstatement_timeout=60000",
            "application_name": schema,
        },
    )
    try:
        migrate(engine)
        yield engine, schema
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
        admin.dispose()


def corpus(at):
    # 100 matches, five verified mirror pairs, 100 unknown-market candidates and 100 exclusions.
    for i in range(SIZE):
        label = i - 1 if i in range(1, 10, 2) else i
        name = "Backend Engineer" if i < 300 else "Platform Engineer"
        if 200 <= i < 300:
            name = "Junior " + name
        unknown = 100 <= i < 200
        yield Observation(
            observation_id=UUID(int=i + 1),
            job_id=UUID(int=label + 1),
            source_key=str(i),
            identity_keys=(("ats:synthetic", str(label)),),
            route=ROUTES[i % 2],
            job_title=f"{name} {i}",
            job_market=() if unknown else ("RU",),
            market_reason="NO_EVIDENCE" if unknown else "HIRING",
            job_status="OPEN",
            collected_at=at - timedelta(minutes=1),
            valid_until=at + timedelta(hours=6),
            retain_until=at + timedelta(days=8),
        )


@dataclass
class Sample:
    seconds: float = 0.0
    error: str | None = None
    run_id: UUID | None = None
    polls: int = 0
    work: float | None = None
    waiting: float | None = None
    start: datetime | None = None
    finish: datetime | None = None


async def submit(client, snapshot, timeout):
    sample = Sample()
    start = perf_counter()
    try:
        async with asyncio.timeout(timeout):
            response = await client.post(
                PATH, json=QUERY, headers={"X-Refresh-Mode": "local", "X-Corpus-Snapshot": snapshot}
            )
            if response.status_code != 202:
                sample.error = f"POST_{response.status_code}"
                return sample
            sample.run_id = UUID(response.json()["search_run_id"])
            while True:
                sample.polls += 1
                reply = await client.get(f"{PATH}/{sample.run_id}")
                if reply.status_code != 200:
                    sample.error = f"GET_{reply.status_code}"
                    return sample
                body = reply.json()
                if body["status"] in {"QUEUED", "PLANNING", "WAITING", "MATCHING", "FINALIZING"}:
                    await asyncio.sleep(POLL)
                    continue
                sample.seconds = perf_counter() - start
                if body["status"] != "COMPLETED":
                    sample.error = "STATUS_" + body["status"]
                    return sample
                report = body["report"]
                sample.work = report["duration_seconds"]
                sample.start = datetime.fromisoformat(body["started_at"])
                sample.finish = datetime.fromisoformat(body["finished_at"])
                sample.waiting = (
                    sample.start - datetime.fromisoformat(body["created_at"])
                ).total_seconds()
                if (
                    body["snapshot_id"] != snapshot
                    or body["mode"] != "local"
                    or report["ingests"]
                    or any(
                        report[k] != v
                        for k, v in {
                            "snapshot": SIZE,
                            "MATCH": 100,
                            "unique": 95,
                            "duplicates": 5,
                            "MARKET_UNKNOWN": 100,
                            "EXCLUDED": 100,
                            "NO_INCLUDE": 9700,
                            "attempts": 0,
                        }.items()
                    )
                ):
                    sample.error = "INVALID_RESULT"
                return sample
    except Exception as exc:  # noqa: BLE001 - count every failure without logging DSNs
        sample.error = type(exc).__name__
        return sample
    finally:
        if not sample.seconds:
            sample.seconds = perf_counter() - start
        if sample.seconds >= timeout:
            sample.error = "TIMEOUT"


async def clients(service, snapshot, token, count, timeout):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(service)),
        base_url="https://bench.invalid",
        headers={"Authorization": "Bearer " + token},
    ) as client:
        samples = []
        for _ in range(0, count, CLIENTS):
            samples.extend(
                await asyncio.gather(
                    *(submit(client, snapshot, timeout) for _ in range(min(CLIENTS, count)))
                )
            )
        return samples


def worker(service, stop):
    errors = Counter()
    while not stop.is_set():
        try:
            if service.work_once():
                continue
        except Exception as exc:  # noqa: BLE001 - count every failure without logging DSNs
            errors[type(exc).__name__] += 1
        stop.wait(POLL)
    return errors


def sample_db(engine, tag, stop):
    # Sample only this run's sessions. Brief waits between samples may go undetected.
    statement = sa.text("""
        SELECT count(*), count(*) FILTER (WHERE wait_event_type='Lock'),
               count(*) FILTER (WHERE wait_event_type='LWLock')
        FROM pg_stat_activity
        WHERE application_name=:tag AND pid<>pg_backend_pid() AND state='active'
    """)
    samples = peak = blocked = lw = peak_wait = 0
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while not stop.is_set():
            active, locks, light = conn.execute(statement, {"tag": tag}).one()
            samples += 1
            peak = max(peak, active)
            peak_wait = max(peak_wait, locks)
            blocked += int(locks > 0)
            lw += int(light > 0)
            stop.wait(0.05)
    return {
        "samples": samples,
        "active_peak": peak,
        "lock_wait_samples": blocked,
        "lwlock_wait_samples": lw,
        "lock_wait_peak_sessions": peak_wait,
    }


def check_rows(engine, samples):
    expected = {UUID(int=i + 1) for i in range(100) if i not in range(1, 10, 2)}
    with engine.connect() as conn:
        ids = {
            row.search_run_id: set(row.jobs)
            for row in conn.execute(
                sa.text("""
            SELECT search_run_id,array_agg(job_id) AS jobs FROM search_result GROUP BY search_run_id
        """)
            )
        }
        evidence = dict(
            conn.execute(
                sa.text("""
            SELECT search_run_id,count(*) FROM match_evidence GROUP BY search_run_id
        """)
            )
            .tuples()
            .all()
        )
    seen = set()
    for item in samples:
        if not item.error and (
            item.run_id in seen
            or ids.get(item.run_id) != expected
            or evidence.get(item.run_id) != SIZE
        ):
            item.error = "PERSISTENCE_MISMATCH"
        seen.add(item.run_id)


def times(values):
    values = sorted(v for v in values if v is not None)
    return {
        name: round(values[math.ceil(q * len(values)) - 1], 5) if values else None
        for name, q in (("p50", 0.50), ("p95", 0.95), ("max", 1))
    }


def peak_mib():
    scale = 1024**2 if sys.platform == "darwin" else 1024
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / scale, 2)


def run(count, timeout, engine, tag):
    now = datetime.now(UTC)
    auth = Credentials(token_bytes(32))
    token = auth.issue(set_password(engine, OWNER, token_urlsafe(), now), now).access_token
    policy = Policy.synthetic(OWNER, ROUTES, now)
    service = TimedService(
        engine,
        credentials=auth,
        policy=policy,
        registry=Registry.synthetic(ROUTES),
        ingestion=SyntheticIngestion(),
    )
    seed(engine, OWNER, corpus(now), now, policy)
    snap = service.store.capture(OWNER, ROUTES, now, policy)
    snapshot = str(snap.snapshot_id)
    if len({row.job_title for row in snap.observations}) != SIZE:
        raise ValueError("Incomplete fixture")
    del snap

    stop = Event()
    with ThreadPoolExecutor(max_workers=CLIENTS + 1) as pool:
        workers = [pool.submit(worker, service, stop) for _ in range(CLIENTS)]
        try:
            warmup = asyncio.run(clients(service, snapshot, token, 1, timeout))[0]
            baseline = peak_mib()
            monitor = pool.submit(sample_db, engine, tag, stop)
            started = perf_counter()
            samples = asyncio.run(clients(service, snapshot, token, count, timeout))
            elapsed = perf_counter() - started
        finally:
            stop.set()
        worker_errors = sum((task.result() for task in workers), Counter())
        waits = monitor.result()
    peak = peak_mib()
    check_rows(engine, [warmup, *samples])
    successes = [s for s in samples if not s.error]
    stages = {"plan_and_read_s": [], "evaluate_and_report_s": [], "finalize_s": []}
    for item in successes:
        marks = service.marks.get(item.run_id, {})
        if "MATCHING" in marks and "FINALIZING" in marks:
            stages["plan_and_read_s"].append((marks["MATCHING"] - item.start).total_seconds())
            stages["evaluate_and_report_s"].append(
                (marks["FINALIZING"] - marks["MATCHING"]).total_seconds()
            )
            stages["finalize_s"].append((item.finish - marks["FINALIZING"]).total_seconds())
    inclusive = times(s.seconds for s in samples)
    passed = (
        not warmup.error
        and not worker_errors
        and not service.ingestion.calls
        and len(successes) == count
        and sorted(s.seconds for s in samples)[math.ceil(0.95 * len(samples)) - 1] <= 2
    )
    return {
        "diagnostic_only": count < 100,
        "target_met": passed,
        "target_p95_s": 2.0,
        "python": platform.python_version(),
        "postgres": ".".join(map(str, engine.dialect.server_version_info)),
        "platform": platform.system(),
        "cpus": os.cpu_count(),
        "cgroup_limits": {
            p.name: p.read_text().strip()
            for p in [Path("/sys/fs/cgroup/cpu.max"), Path("/sys/fs/cgroup/memory.max")]
            if p.is_file()
        },
        "stages": {k: times(v) for k, v in stages.items()},
        "rows": SIZE,
        "clients": CLIENTS,
        "worker_threads": CLIENTS,
        "warmup_s": round(warmup.seconds, 5),
        "warmup_error": warmup.error,
        "attempts": len(samples),
        "successful": len(successes),
        "errors": dict(Counter(s.error for s in samples if s.error)),
        "worker_errors": dict(worker_errors),
        "provider_reads": len(service.ingestion.calls),
        "elapsed_s": round(elapsed, 5),
        "timeout_s": timeout,
        "poll_interval_s": POLL,
        "polls": sum(s.polls for s in samples),
        "all_s": inclusive,
        "success_s": times(s.seconds for s in successes),
        "queue_s": times(s.waiting for s in successes),
        "execution_s": times(s.work for s in successes),
        "peak_rss_after_warmup_mib": baseline,
        "peak_rss_mib": peak,
        "postgres_activity": waits,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()
    if (
        args.requests < CLIENTS
        or args.requests % CLIENTS
        or args.timeout <= 0
        or not math.isfinite(args.timeout)
    ):
        parser.error("Use a positive timeout and at least five requests in multiples of five.")
    try:
        with database() as (engine, tag):
            result = run(args.requests, args.timeout, engine, tag)
    except Exception as exc:  # noqa: BLE001 - count every failure without logging DSNs
        print(
            json.dumps(
                {
                    "setup_or_probe_error": type(exc).__name__,
                    "hint": "Check SEARCH_TEST_DATABASE_URL for loopback se_test_* and schema privileges.",
                }
            )
        )
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["target_met"] else 1


if __name__ == "__main__":
    sys.exit(main())

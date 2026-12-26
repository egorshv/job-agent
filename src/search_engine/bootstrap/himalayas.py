"""One authorized P12 search subscription, gated by the PostgreSQL scheduler."""

import json
from datetime import timedelta
from hashlib import sha256
from time import monotonic, sleep

from search_engine.ports import IngestFacts
from search_engine.storage import tables as t
from search_engine.storage.ingest import Page
from search_engine.transport.http import Fault, Http
from search_engine.worker.scheduler import Budget, Limit, Scheduler


class LiveSearch:
    def __init__(self, db, permits, clock, token=None, *, transport=None, interactive=False):
        self.interactive = interactive
        self.db, self.permits, self.clock = db, permits, clock
        self.token, self.transport = token, transport

    def refresh(self, owner, plans, at, policy):
        from search_engine.providers.himalayas import Himalayas

        r = self.permits.route
        phrases = tuple(
            dict.fromkeys(
                q
                for p in plans
                if p.route == r and p.selected and p.reason == "REFRESH"
                for q in p.phrases
            )
        )
        if not phrases or owner != self.permits.grants[0].owner or policy.synthetic_only:
            return ()
        scope = sha256(json.dumps(sorted(phrases)).encode()).hexdigest()
        scheduler = Scheduler(self.db, policy, self.clock)
        # Local UI status checks expire after 15 minutes. Do not serve four-hour
        # search-cache hits as proof that a vacancy remains open.
        interval = timedelta(minutes=14) if self.interactive else timedelta(hours=4)
        ticket = scheduler.acquire(owner, r, "p12", scope, interval=interval)
        if ticket is None:
            return ()
        if not ticket.lease:
            end = monotonic() + 15
            while monotonic() < end:
                fact = scheduler.result(ticket)
                if fact:
                    return (fact,)
                sleep(0.1)
            return (
                IngestFacts(
                    ingest_id=ticket.ingest_id,
                    provider_id="P12",
                    route=r,
                    status="FAILED",
                    warnings=("REFRESH_TIMEOUT",),
                ),
            )
        budget = Budget(
            self.db,
            owner,
            (
                Limit("account:p12", self.permits.per_minute, timedelta(minutes=1)),
                Limit("account:p12", self.permits.per_day, timedelta(days=1)),
            ),
            self.clock,
            route=r,
        )
        attempts = []
        try:
            with Http(
                owner,
                r,
                policy,
                self.clock,
                budget,
                transport=self.transport,
                total_seconds=75 if self.interactive else None,
                retries=0 if self.interactive else 2,
            ) as http:
                attempts = http.attempts
                client = Himalayas(
                    http,
                    token=self.token,
                    max_pages=self.permits.pages,
                    verify_status=True,
                    worldwide=self.interactive,
                    max_checks=12 if self.interactive else None,
                )
                batch = client.search(phrases)
            page = Page(
                route=r,
                account_ref="p12",
                scope=scope,
                ingest_id=ticket.ingest_id,
                expected_revision=ticket.revision,
                delivery_key=str(ticket.ingest_id),
                items=batch.observations,
                rejected=("INVALID_RECORD",) * batch.invalid + ("STATUS_LIMIT",) * batch.skipped,
            )
            facts = scheduler.publish(ticket, page)
        except (Fault, PermissionError, ValueError) as exc:
            code = (
                exc.code
                if isinstance(exc, Fault)
                else "POLICY_CHANGED"
                if isinstance(exc, PermissionError)
                else "SCHEMA_ERROR"
            )
            scheduler.fail(ticket, code)
            return (
                IngestFacts(
                    ingest_id=ticket.ingest_id,
                    provider_id="P12",
                    route=r,
                    status="FAILED",
                    attempts=tuple(attempts),
                    warnings=(code,),
                ),
            )
        warnings = set(batch.warnings)
        if batch.truncated:
            warnings.add("TRUNCATED")
        if batch.invalid:
            warnings.add("INVALID_RECORD")
        # A repeated guid in the same logical poll is unchanged, never another job.
        facts = facts.model_copy(
            update={
                "route": r,
                "attempts": batch.attempts,
                "received": facts.received + batch.duplicates,
                "unchanged": facts.unchanged + batch.duplicates,
                "warnings": tuple(sorted(warnings)),
                "status": "PARTIAL" if warnings else "SUCCEEDED",
            }
        )
        with self.db.begin() as conn:
            conn.execute(
                t.ingest_run.update()
                .filter_by(owner=owner, ingest_id=ticket.ingest_id)
                .values(
                    status=facts.status,
                    facts=facts.model_dump(
                        mode="json", exclude={"ingest_id", "provider_id", "status"}
                    ),
                )
            )
        return (facts,)

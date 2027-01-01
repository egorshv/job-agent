"""Shared publication path for bounded searches, XML and mail subscriptions."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import monotonic, sleep

import sqlalchemy as sa

from search_engine.ports import IngestFacts
from search_engine.providers.catalog import CAREER_BOARDS
from search_engine.storage import tables as t
from search_engine.storage.ingest import Conflict, Page
from search_engine.transport.http import Fault, Http
from search_engine.worker.scheduler import Budget, Limit, Scheduler


class ScheduledRead:
    """Run a single provider-specific read under one lease and account budget."""

    def __init__(
        self,
        db,
        permits,
        clock,
        *,
        read,
        interval,
        feed=False,
        transport=None,
        interactive=True,
    ):
        self.db, self.permits, self.clock = db, permits, clock
        self.read, self.interval, self.feed = read, interval, feed
        self.transport, self.interactive = transport, interactive

    def _next_allowed_at(self, exc):
        if self.permits.route.provider_id not in CAREER_BOARDS or not isinstance(exc, Fault):
            return None
        # A denial blocks this board profile for the lifetime of its temporary
        # database, including app restarts. Leave room for timezone conversion.
        blocked = datetime(9999, 1, 1, tzinfo=UTC)
        if exc.code == "ACCESS_DENIED":
            return blocked
        if exc.retry_after is not None:
            now = self.clock()
            # Retry-After is untrusted and can exceed datetime's range.
            if exc.retry_after >= (blocked - now).total_seconds():
                return blocked
            return now + timedelta(seconds=exc.retry_after)
        return None

    def refresh(self, owner, plans, at, policy):
        r = self.permits.route
        account = r.provider_id.lower()
        refresh = [p for p in plans if p.route == r and p.selected and p.reason == "REFRESH"]
        phrases = tuple(dict.fromkeys(q for p in refresh for q in p.phrases))
        if (
            not refresh
            or (not self.feed and not phrases)
            or owner != self.permits.grants[0].owner
            or policy.synthetic_only
        ):
            return ()
        scope = "feed" if self.feed else sha256(json.dumps(sorted(phrases)).encode()).hexdigest()
        fetch_scope = refresh[0].fetch_scope
        if fetch_scope:
            scope = f"{scope}:{fetch_scope}"
        scheduler = Scheduler(self.db, policy, self.clock)
        ticket = scheduler.acquire(owner, r, account, scope, interval=self.interval)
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
                    provider_id=r.provider_id,
                    route=r,
                    status="FAILED",
                    warnings=("REFRESH_TIMEOUT",),
                ),
            )
        budget = Budget(
            self.db,
            owner,
            (
                Limit("account:" + account, self.permits.per_minute, timedelta(minutes=1)),
                Limit("account:" + account, self.permits.per_day, timedelta(days=1)),
            ),
            self.clock,
            route=r,
        )
        cursor = None
        if self.feed:
            with self.db.connect() as conn:
                cursor = conn.scalar(
                    sa.select(t.checkpoint.c.cursor).filter_by(
                        **ticket.key, generation=0, revision=ticket.revision
                    )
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
                batch = self.read(http, cursor if self.feed else phrases, fetch_scope)
            page = Page(
                route=r,
                account_ref=account,
                scope=scope,
                ingest_id=ticket.ingest_id,
                expected_revision=ticket.revision,
                delivery_key=str(ticket.ingest_id),
                items=batch.observations,
                cursor=batch.cursor,
                replace_feed=batch.replace_feed,
                rejected=("INVALID_RECORD",) * batch.invalid + ("STATUS_LIMIT",) * batch.skipped,
            )
            facts = scheduler.publish(ticket, page)
        except (Fault, PermissionError, ValueError, Conflict) as exc:
            code = (
                exc.code
                if isinstance(exc, Fault)
                else "POLICY_CHANGED"
                if isinstance(exc, PermissionError)
                else "SCHEMA_ERROR"
            )
            scheduler.fail(ticket, code, next_allowed_at=self._next_allowed_at(exc))
            return (
                IngestFacts(
                    ingest_id=ticket.ingest_id,
                    provider_id=r.provider_id,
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
        # A repeated source key in the same logical poll is unchanged, never another job.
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

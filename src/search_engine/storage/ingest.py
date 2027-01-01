"""Atomic page intake. All arguments are pre-mapped; no network calls in transactions."""

import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import sqlalchemy as sa
from pydantic import Field
from sqlalchemy.dialects.postgresql import insert

from search_engine.domain.identity import decide_identity, revision
from search_engine.ports import OPTIONAL_FIELDS, IngestFacts, Observation, Policy, Record, Route
from search_engine.worker.queue import Lease, enqueue, finish

from . import tables as t


class Conflict(Exception):
    """Inconsistent delivery or cursor. The transaction must roll back."""


def route_id(route: Route) -> str:
    return f"{route.provider_id}:{route.channel}:{route.policy_revision}"


def _digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _lock(conn, keys, namespace=1):
    # All writers use identical ordering, regardless of input order.
    conn.execute(
        sa.text("""
        SELECT pg_advisory_xact_lock(:namespace, id) FROM (
          SELECT DISTINCT (hashtext(key) & 2047) id FROM unnest(CAST(:keys AS text[])) AS key
          ORDER BY id
        ) AS ids
    """),
        {"keys": list(keys), "namespace": namespace},
    )


def _guard_route(conn: sa.Connection, owner: str, rid: str) -> None:
    """Serialize inbox and page writers against durable revocation until commit."""
    conn.execute(
        sa.text("select pg_advisory_xact_lock_shared(3,hashtext(:key))"), {"key": owner + ":" + rid}
    )
    if conn.scalar(sa.select(t.revocation.c.route_id).filter_by(owner=owner, route_id=rid)):
        raise PermissionError("REVOKED")


def accept_event(
    conn: sa.Connection,
    owner: str,
    route: Route,
    account_ref: str,
    event_key: str,
    digest: str,
    at: datetime,
) -> UUID:
    """Store an already verified event reference, never its raw body."""
    key = {
        "owner": owner,
        "route_id": route_id(route),
        "account_ref": account_ref,
        "event_key": event_key,
    }
    _guard_route(conn, owner, key["route_id"])
    work_key = _digest(key)
    _lock(conn, [work_key])
    previous = conn.execute(sa.select(t.inbox).filter_by(**key)).one_or_none()
    if previous:
        if previous.digest != digest:
            raise Conflict("EVENT_CONTENT_CHANGED")
        return previous.task_id
    task_id = enqueue(conn, owner, "ingest", work_key, key, at)
    conn.execute(t.inbox.insert().values(**key, digest=digest, task_id=task_id, received_at=at))
    return task_id


class Page(Record):
    route: Route
    account_ref: str
    scope: str
    delivery_key: str
    ingest_id: UUID = Field(default_factory=uuid4)
    mapper_version: str = "v1"
    generation: int = Field(default=0, ge=0)
    expected_revision: int = Field(default=0, ge=0)
    cursor: str | None = None
    replace_feed: bool = False
    publish: bool = True
    items: tuple[Observation, ...]
    rejected: tuple[str, ...] = ()  # field/error codes only


def _check(conn, owner, page, at, policy):
    _guard_route(conn, owner, route_id(page.route))
    fields = frozenset(
        name
        for name in OPTIONAL_FIELDS
        if any(getattr(row, name) is not None for row in page.items)
    )
    for op in ("process", "store"):
        decision = policy.check(owner, page.route, op, at, fields=fields)
        if not decision.allowed:
            raise PermissionError(decision.reason)
    if not decision.valid_until or decision.valid_until <= at:
        raise PermissionError("NO_STORAGE_WINDOW")
    return decision.valid_until


def _fingerprint(row):
    # A replay can be mapped to fresh UUIDs and timestamps. Compare the mapped content.
    return _digest(
        row.model_dump(
            mode="json",
            exclude={"observation_id", "job_id", "collected_at", "valid_until", "retain_until"},
        )
    )


def _many(conn, table, rows):
    # Bound SQL parameters. Psycopg can insert a full synthetic corpus in a few trips.
    for i in range(0, len(rows), 500):
        conn.execute(insert(table).values(rows[i : i + 500]))


def _pairs(keys):
    """Bound query depth for large pages via parallel PostgreSQL arrays."""
    pairs = list(keys)
    return sa.select(
        sa.func.unnest(sa.literal([k[0] for k in pairs], sa.ARRAY(sa.Text))),
        sa.func.unnest(sa.literal([k[1] for k in pairs], sa.ARRAY(sa.Text))),
    )


def _close_publication(conn, owner, listing_id, at):
    """A P12 closure applies to the listing, even if a different query found it."""
    c = t.observation.c
    ids = sa.select(c.observation_id).where(c.owner == owner, c.listing_id == listing_id)
    members = t.snapshot_member.c
    affected = sa.select(members.snapshot_id).where(
        members.owner == owner, members.observation_id.in_(ids)
    )
    snap = t.snapshot.c
    conn.execute(
        t.snapshot.update()
        .where(snap.owner == owner, snap.snapshot_id.in_(affected))
        .values(expires_at=sa.func.least(snap.expires_at, at))
    )
    conn.execute(t.observation.delete().where(c.owner == owner, c.listing_id == listing_id))


def _marker(row):
    # Keep only the short-lived evidence needed to prevent stale reappearance.
    return Observation(
        route=row.route,
        source_key=row.source_key,
        namespace=row.namespace,
        observation_id=row.observation_id,
        job_id=row.job_id,
        job_status="CLOSED",
        job_title="[CLOSED]",
        job_market=(),
        market_reason="CLOSED",
        collected_at=row.collected_at,
        retain_until=min(row.retain_until, row.collected_at + timedelta(minutes=15)),
        link_permitted=False,
    )


def _apply_items(conn, owner, page, at, until, *, synthetic):
    rid = route_id(page.route)
    keys = {(o.namespace, o.source_key) for o in page.items}
    strong = {k for o in page.items for k in o.identity_keys}
    _lock(
        conn,
        [_digest([owner, page.route.provider_id, *k]) for k in keys]
        + [_digest([owner, *k]) for k in strong],
        namespace=2,
    )
    # Look up the current publications and all keys attached to candidate jobs.
    listing = t.source_listing.c
    link = t.job_link.c
    rows = conn.execute(
        sa.select(listing.namespace, listing.source_key, listing.listing_id, link.job_id)
        .select_from(t.source_listing.join(t.job_link))
        .where(
            listing.owner == owner,
            listing.provider_id == page.route.provider_id,
            link.until.is_(None),
            sa.tuple_(listing.namespace, listing.source_key).in_(_pairs(keys)),
        )
    )
    listings = {(r.namespace, r.source_key): (r.listing_id, r.job_id) for r in rows}
    jobs = {j for _, j in listings.values()}
    ik = t.identity_key.c
    if strong:
        jobs.update(
            conn.scalars(
                sa.select(ik.job_id).where(
                    ik.owner == owner, sa.tuple_(ik.namespace, ik.external_key).in_(_pairs(strong))
                )
            )
        )
    if synthetic:
        jobs.update(
            conn.scalars(
                sa.select(t.job.c.job_id).where(
                    t.job.c.owner == owner, t.job.c.job_id.in_([o.job_id for o in page.items])
                )
            )
        )
    by_key = {}
    by_job = defaultdict(dict)
    for row in conn.execute(
        sa.select(t.identity_key).where(ik.owner == owner, ik.job_id.in_(jobs))
    ):
        by_key[(row.namespace, row.external_key)] = row.job_id
        by_job[row.job_id][row.namespace] = row.external_key
    obs = t.observation.c
    previous = {}
    current = {}
    if listings and page.route.provider_id == "P12":
        # Reads and writes are fenced by the publication lock shared by every scope.
        rows = conn.execute(
            sa.select(obs.listing_id, obs.last_seen_at, obs.status)
            .where(
                obs.owner == owner,
                obs.listing_id.in_([k for k, _ in listings.values()]),
                obs.superseded_at.is_(None),
            )
            .distinct(obs.listing_id)
            .order_by(obs.listing_id, obs.last_seen_at.desc(), obs.observation_id)
        )
        current = {r.listing_id: r for r in rows}
    if listings:
        latest = sa.select(t.observation).where(
            obs.owner == owner,
            obs.route_id == rid,
            obs.listing_id.in_([k for k, _ in listings.values()]),
            obs.generation == page.generation,
            obs.scope == page.scope,
            obs.account_ref == page.account_ref,
            obs.superseded_at.is_(None),
        )
        previous = {r.listing_id: r for r in conn.execute(latest)}
    inserts = defaultdict(list)
    counts = defaultdict(int)
    replaced = []
    seen = {}
    renew_on_poll = page.route.channel == "REST" and page.route.provider_id in {
        "P16",
        "P17",
        "P18",
        "ROK",
    }
    for o in page.items:
        key = o.namespace, o.source_key
        lid, linked = listings.get(key, (uuid4(), None))
        closing = page.route.provider_id == "P12" and o.job_status == "CLOSED"
        if closing:
            o = _marker(o)
        latest = current.get(lid)
        if latest and (
            latest.last_seen_at > o.collected_at
            or (
                latest.status == "CLOSED"
                and not closing
                and (o.job_status != "OPEN" or latest.last_seen_at == o.collected_at)
            )
        ):
            counts["identity_conflict"] += 1
            continue
        old = previous.get(lid)
        terms = dict(o.identity_keys)
        decision = decide_identity(
            o.identity_keys,
            by_key,
            by_job,
            previous_id=linked,
            candidate_id=o.job_id if synthetic else None,
        )
        chosen = decision.job_id or uuid4()
        if decision.action in ("CONFLICT", "REVIEW"):
            counts["identity_conflict"] += 1
            continue
        fingerprint = _fingerprint(o)
        if key in seen:
            counts["unchanged" if seen[key] == fingerprint else "identity_conflict"] += 1
            continue
        seen[key] = fingerprint
        expiry = min(o.retain_until, until)
        if closing:
            _close_publication(conn, owner, lid, o.collected_at)
        elif old:
            # A newer full feed has its own observation and retention window,
            # even when the job fields are unchanged. Replays keep the old version.
            newer_feed = page.replace_feed and o.collected_at > old.last_seen_at
            if old.content_hash == fingerprint and not newer_feed:
                counts["unchanged"] += 1
                if o.collected_at > old.last_seen_at:
                    # A fresh poll can renew the listing. Existing snapshots keep their deadlines.
                    if not renew_on_poll:
                        expiry = min(old.retain_until, expiry)
                    conn.execute(
                        t.observation.update()
                        .where(obs.owner == owner, obs.observation_id == old.observation_id)
                        .values(
                            last_seen_at=o.collected_at,
                            valid_until=o.valid_until,
                            retain_until=expiry,
                        )
                    )
                continue
            before = Observation.model_validate(old.body)
            before = before.model_copy(update={"collected_at": old.last_seen_at})
            if revision(before, o, unchanged=False) == "REVIEW":
                counts["identity_conflict"] += 1
                continue
            replaced.append(old.observation_id)
        counts["updated" if old else "new"] += 1
        if chosen not in jobs:
            inserts[t.job].append({"owner": owner, "job_id": chosen})
            jobs.add(chosen)
        for ns, v in terms.items():
            if (ns, v) not in by_key:
                inserts[t.identity_key].append(
                    {"owner": owner, "namespace": ns, "external_key": v, "job_id": chosen}
                )
                by_key[(ns, v)] = chosen
                by_job[chosen][ns] = v
        if not linked:
            listings[key] = lid, chosen
            inserts[t.source_listing].append(
                {
                    "owner": owner,
                    "provider_id": page.route.provider_id,
                    "namespace": o.namespace,
                    "source_key": o.source_key,
                    "listing_id": lid,
                }
            )
            inserts[t.job_link].append(
                {
                    "owner": owner,
                    "listing_id": lid,
                    "job_id": chosen,
                    "since": at,
                    "reason": "STRONG_KEY" if terms else "PUBLICATION",
                }
            )
        mapped = o.model_copy(update={"job_id": chosen, "retain_until": expiry})
        inserts[t.observation].append(
            {
                "owner": owner,
                "observation_id": o.observation_id,
                "listing_id": lid,
                "job_id": chosen,
                "route_id": rid,
                "policy_revision": page.route.policy_revision,
                "ingest_id": page.ingest_id,
                "mapper_version": page.mapper_version,
                "delivery_key": page.delivery_key,
                "item_key": _digest(key),
                "scope": page.scope,
                "generation": page.generation,
                "account_ref": page.account_ref,
                "content_hash": fingerprint,
                "collected_at": o.collected_at,
                "last_seen_at": o.collected_at,
                "retain_until": expiry,
                "valid_until": o.valid_until,
                "markets": list(o.job_market),
                "status": o.job_status,
                "body": mapped.model_dump(mode="json"),
            }
        )
    if replaced:
        conn.execute(
            t.observation.update()
            .where(obs.owner == owner, obs.observation_id.in_(replaced))
            .values(
                superseded_at=at,
                retain_until=sa.func.least(obs.retain_until, at + timedelta(days=30)),
            )
        )
    for tab in (t.job, t.identity_key, t.source_listing, t.job_link, t.observation):
        _many(conn, tab, inserts[tab])
    return counts


def _record(conn, owner, page, at, policy, *, synthetic=False):
    if any(
        o.route != page.route or o.retain_until <= at or o.collected_at > at for o in page.items
    ):
        raise Conflict("INVALID_OBSERVATION")
    rid = route_id(page.route)
    until = _check(conn, owner, page, at, policy)
    partition = {
        "owner": owner,
        "route_id": rid,
        "account_ref": page.account_ref,
        "scope": page.scope,
    }
    cp = {**partition, "generation": page.generation}
    receipt = {
        "owner": owner,
        "route_id": rid,
        "account_ref": page.account_ref,
        "delivery_key": page.delivery_key,
        "mapper_version": page.mapper_version,
    }
    _lock(conn, [_digest(receipt), _digest(partition)])
    previous = conn.execute(sa.select(t.page_receipt).filter_by(**receipt)).one_or_none()
    digest = _digest(
        [
            page.scope,
            page.generation,
            page.cursor,
            page.publish,
            *([page.replace_feed] if page.replace_feed else []),
            page.rejected,
            [_fingerprint(o) for o in page.items],
        ]
    )
    if previous:
        if previous.digest != digest:
            raise Conflict("PAGE_CONTENT_CHANGED")
        return IngestFacts.model_validate(previous.facts)
    conn.execute(insert(t.checkpoint).values(**cp).on_conflict_do_nothing())
    state = conn.execute(sa.select(t.checkpoint).filter_by(**cp).with_for_update()).one()
    if state.revision != page.expected_revision or (page.generation and state.published_at):
        raise Conflict("CHECKPOINT_CHANGED")
    if page.generation and conn.scalar(
        sa.select(t.checkpoint.c.generation)
        .filter_by(**partition)
        .where(
            t.checkpoint.c.generation > page.generation, t.checkpoint.c.published_at.is_not(None)
        )
    ):
        raise Conflict("OBSOLETE_GENERATION")
    run_key = {"owner": owner, "ingest_id": page.ingest_id}
    conn.execute(
        insert(t.ingest_run)
        .values(
            **run_key,
            route_id=rid,
            scope=page.scope,
            adapter_version=page.mapper_version,
            status="RUNNING",
            started_at=at,
        )
        .on_conflict_do_nothing()
    )
    run = conn.execute(sa.select(t.ingest_run).filter_by(**run_key).with_for_update()).one()
    if run.route_id != rid or run.scope != page.scope or run.adapter_version != page.mapper_version:
        raise Conflict("WRONG_INGEST")
    if page.replace_feed and (
        page.route.provider_id != "P14"
        or page.route.channel != "XML"
        or page.generation
        or not page.publish
        or not page.items
        or page.rejected
    ):
        raise Conflict("INCOMPLETE_REPLACEMENT")
    counts = _apply_items(conn, owner, page, at, until, synthetic=synthetic)
    if page.replace_feed:
        if counts.get("identity_conflict"):
            raise Conflict("INCOMPLETE_REPLACEMENT")
        # One complete XML document per transaction. Missing rows leave this
        # snapshot without asserting that the employer closed the position.
        obs = t.observation.c
        keys = [_digest((row.namespace, row.source_key)) for row in page.items]
        conn.execute(
            t.observation.update()
            .filter_by(**cp)
            .where(obs.superseded_at.is_(None), obs.item_key.not_in(keys))
            .values(superseded_at=at)
        )
    facts = IngestFacts(
        ingest_id=page.ingest_id,
        provider_id=page.route.provider_id,
        received=len(page.items) + len(page.rejected),
        invalid=len(page.rejected),
        **counts,
    )
    conn.execute(
        t.page_receipt.insert().values(
            **receipt,
            digest=digest,
            received_at=at,
            facts=facts.model_dump(mode="json"),
            ingest_id=page.ingest_id,
            rejections=list(page.rejected),
        )
    )
    totals = {
        k: run.facts.get(k, 0) + getattr(facts, k)
        for k in ("received", "invalid", "new", "updated", "unchanged", "identity_conflict")
    }
    conn.execute(
        t.ingest_run.update()
        .filter_by(**run_key)
        .values(
            facts=totals,
            status="SUCCEEDED" if page.publish else "RUNNING",
            finished_at=at if page.publish else None,
        )
    )
    result = conn.execute(
        t.checkpoint.update()
        .filter_by(**cp, revision=page.expected_revision)
        .values(
            cursor=page.cursor,
            revision=page.expected_revision + 1,
            published_at=at if page.publish else None,
        )
    )
    if result.rowcount != 1:
        raise Conflict("CHECKPOINT_CHANGED")
    if page.publish and page.generation:
        c = t.observation.c
        conn.execute(
            t.observation.update()
            .filter_by(**partition)
            .where(c.generation < page.generation, c.superseded_at.is_(None))
            .values(
                superseded_at=at,
                retain_until=sa.func.least(c.retain_until, at + timedelta(days=30)),
            )
        )
    return facts


def visible(owner: str):
    """Select latest published versions only. A partial replacement never leaks."""
    c = t.observation.c
    cp = t.checkpoint.c
    return (
        sa.select(t.observation)
        .join(
            t.checkpoint,
            sa.and_(
                c.owner == cp.owner,
                c.route_id == cp.route_id,
                c.account_ref == cp.account_ref,
                c.generation == cp.generation,
                c.scope == cp.scope,
            ),
        )
        .where(c.owner == owner, c.superseded_at.is_(None), cp.published_at.is_not(None))
    )


def commit_page(
    conn: sa.Connection,
    lease: Lease,
    page: Page,
    at: datetime,
    policy: Policy,
    *,
    clock: Callable[[], datetime] | None = None,
) -> IngestFacts:
    """Called inside engine.begin(). Lease and policy checks are repeated before return."""
    if lease.kind != "ingest" or any(
        field in lease.payload and lease.payload[field] != value
        for field, value in (
            ("route_id", route_id(page.route)),
            ("account_ref", page.account_ref),
            ("scope", page.scope),
        )
    ):
        raise Conflict("WRONG_TASK")
    facts = _record(conn, lease.owner, page, at, policy)
    now = clock() if clock else at
    _check(conn, lease.owner, page, now, policy)
    finish(conn, lease, now)
    return facts


def seed(
    engine: sa.Engine, owner: str, observations: Iterable[Observation], at: datetime, policy: Policy
) -> tuple[IngestFacts, ...]:
    """Synthetic fixtures only. Preserve fixture IDs without bypassing admission and expiry."""
    batches = defaultdict(list)
    for row in observations:
        batches[row.route].append(row)
    result = []
    with engine.begin() as conn:
        for route, rows in batches.items():
            state = conn.scalar(
                sa.select(t.checkpoint.c.revision).filter_by(
                    owner=owner,
                    route_id=route_id(route),
                    account_ref="synthetic",
                    scope="local",
                    generation=0,
                )
            )
            page = Page(
                route=route,
                account_ref="synthetic",
                scope="local",
                delivery_key=str(uuid4()),
                expected_revision=state or 0,
                items=tuple(rows),
            )
            result.append(_record(conn, owner, page, at, policy, synthetic=True))
            _check(conn, owner, page, at, policy)
    return tuple(result)

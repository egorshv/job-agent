"""Recompute the recipient's matches after authorization. Never expose the owner report."""

import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qsl, urlsplit

from sqlalchemy import select

from search_engine.bootstrap import Problem
from search_engine.domain.freshness import observation_status
from search_engine.ports import SnapshotGone, restrict_fields
from search_engine.ports.schema import PAGE
from search_engine.storage import tables as t


def _safe(value):
    if (
        not value
        or not value.startswith("https://")
        or any(ord(c) < 33 or ord(c) > 126 for c in value)
    ):
        return False
    try:
        parts = urlsplit(value)
        return bool(
            parts.hostname
            and parts.username is None
            and not parts.fragment
            and parts.port in (None, 443)
            and "\\" not in value
            and all(
                k == "utm_source" and v == "api"
                for k, v in parse_qsl(parts.query, keep_blank_values=True)
            )
        )
    except ValueError:
        return False


def _window(cursor, secret, scope, count, size):
    def sign(index):
        message = json.dumps([scope, index], separators=(",", ":")).encode()
        raw = index.to_bytes(8, "big") + hmac.digest(secret, message, "sha256")
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    index = 0
    if cursor is not None:
        if len(cursor) != 54 or not cursor.isascii():
            raise Problem(409, "STALE_CURSOR")
        try:
            index = int.from_bytes(
                base64.b64decode(cursor + "==", altchars=b"-_", validate=True)[:8], "big"
            )
        except ValueError:
            raise Problem(409, "STALE_CURSOR") from None
        if not 0 < index < count or not hmac.compare_digest(cursor, sign(index)):
            raise Problem(409, "STALE_CURSOR")
    stop = index + size
    return slice(index, stop), sign(stop) if stop < count else None


def _source(row):
    source = {
        "reference": str(row.observation_id),
        "provider_id": row.route.provider_id,
        "channel": row.route.channel,
        "collected_at": row.collected_at.isoformat(),
        "policy_revision": row.route.policy_revision,
    }
    if _safe(row.source_url):
        source["source_url"] = row.source_url
    if row.route.provider_id == "P12":
        source["attribution_url"] = row.attribution_url
    return source


def _item(result, rows, keywords, deadlines):
    primary = rows[result.representative]
    sources = [_source(rows[r]) for r in result.references]
    attribution = any(s["provider_id"] == "P12" for s in sources)
    item = {
        "job_id": str(result.job_id),
        "job_title": primary.job_title,
        "job_market": sorted(set(primary.job_market)),
        "market_reason": primary.market_reason,
        "job_status": primary.job_status,
        "freshness": "FRESH",
        "valid_until": min(deadlines[r] for r in result.references).isoformat(),
        "sources": sources,
        "match": {
            "matching_status": "MATCH",
            "matched_keywords": list(keywords[result.representative]),
            "matching_source_reference": str(result.representative),
            "title_conflict": result.title_conflict,
        },
        "usage": {
            "purpose": "LOCAL_DOWNSTREAM",
            "external_transfer": False,
            "external_llm": False,
            "visible_attribution": attribution,
        },
    }
    # No application action or description in the v1 default projection.
    return item


def project(service, actor, run_id, cursor):
    run = service.get(actor.owner, run_id)
    if run.status not in {"COMPLETED", "PARTIAL"} or not run.report:
        if "SNAPSHOT_GONE" in run.warnings:
            raise SnapshotGone
        raise Problem(409, "DELIVERY_NOT_READY")
    if not service.cursor_secret:
        raise Problem(403, "DELIVERY_DISABLED")
    at = service.clock()
    generation = service.policy.generation
    snapshot = service.store.read(actor.owner, run.snapshot_id, at, service.policy)
    inactive = service.store.unavailable(actor.owner, run.snapshot_id, at)
    # An operator-visible job can never be resurrected by hiding the only disqualifying row.
    with service.db.connect() as conn:
        original = set(
            conn.scalars(
                select(t.match_evidence.c.observation_id).filter_by(
                    owner=actor.owner, search_run_id=run_id, reason="MATCH"
                )
            )
        )
    decisions = {
        r: service.policy.check(actor.owner, r, "deliver", at, recipient=actor.recipient)
        for r in snapshot.routes
    }
    rows, deadlines = {}, {}
    for row in snapshot.observations:
        d = decisions[row.route]
        ref = row.observation_id
        if (
            not d.allowed
            or not d.valid_until
            or not row.link_permitted
            or ref in inactive
            or observation_status(row, at) != "FRESH"
        ):
            continue
        row = restrict_fields(row, d)
        if row.route.provider_id == "P12" and not _safe(row.attribution_url):
            continue
        rows[ref] = row
        deadlines[ref] = min(
            t
            for t in (
                row.valid_until,
                row.expires_at,
                row.retain_until,
                d.valid_until,
                snapshot.expires_at,
            )
            if t
        )
    evaluation = service.search.evaluate(
        run.normalized, snapshot.model_copy(update={"observations": tuple(rows.values())})
    )
    keywords = {e.observation_id: e.matched_keywords for e in evaluation.evidence}
    groups = [g for g in evaluation.results if original.issuperset(g.references)]
    sources = sorted({rows[ref].route.provider_id for group in groups for ref in group.references})
    degraded = any(run.report["outcomes"][p] == "degraded" for p in sources)
    # Bind the cursor to exactly the authorized membership, owner, principal and access revision.
    digest = hashlib.sha256()
    for group in groups:
        digest.update(group.job_id.bytes)
        for ref in group.references:
            digest.update(ref.bytes)
            digest.update(deadlines[ref].isoformat().encode())
    scope = [
        actor.owner,
        actor.recipient,
        str(run_id),
        generation,
        1,
        snapshot.expires_at.isoformat(),
        digest.hexdigest(),
        actor.settings.page_size,
    ]
    index, following = _window(
        cursor, service.cursor_secret, scope, len(groups), actor.settings.page_size
    )
    page = {
        "version": "1.0",
        "search_run_id": str(run_id),
        "snapshot_id": str(run.snapshot_id),
        "as_of": snapshot.as_of.isoformat(),
        "projection_version": 1,
        "market": run.normalized.market,
        "matching_rule_version": "title-v1",
        "report": {
            "status": "PARTIAL" if degraded else "COMPLETED",
            "coverage": "LIMITED" if sources else "NONE",
            "warnings": ["LIMITED_COVERAGE"] if degraded else [],
            "unique_deliverable": len(groups),
            "sources": sources,
        },
        "items": [_item(g, rows, keywords, deadlines) for g in groups[index]],
        "next_cursor": following,
    }
    if not PAGE.is_valid(page):
        raise Problem(409, "PROJECTION_INVALID")
    # Revocation in a second process does not increment the in-process generation.
    end = service.clock()
    if service.store.unavailable(actor.owner, run.snapshot_id, end) != inactive:
        raise Problem(409, "AVAILABILITY_CHANGED")
    for route, decision in decisions.items():
        current = service.policy.check(
            actor.owner, route, "deliver", end, recipient=actor.recipient
        )
        if current != decision:
            raise Problem(409, "ACCESS_CHANGED")
    with service.db.connect() as conn:
        service._validate_manifest(conn, actor.owner, run.snapshot_id, end)
    if service.policy.generation != generation or any(
        deadlines[ref] <= end for g in groups for ref in g.references
    ):
        raise Problem(409, "ACCESS_CHANGED")
    return page

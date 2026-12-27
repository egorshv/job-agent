"""Compute operator metrics from immutable facts. Never include this report in delivery."""

from collections import Counter, defaultdict
from statistics import median
from uuid import UUID

from search_engine.domain.market import VERSION as MARKET_VERSION
from search_engine.domain.title import UNICODE_VERSION
from search_engine.domain.title import VERSION as TITLE_VERSION
from search_engine.ports import Evaluation, IngestFacts, Plan, Snapshot

_PROVIDERS = tuple(f"P{i:02}" for i in range(1, 16))
_REASONS = (
    "CLOSED",
    "STALE",
    "FRESHNESS_UNKNOWN",
    "MARKET_UNKNOWN",
    "OTHER_MARKET",
    "NO_INCLUDE",
    "EXCLUDED",
    "MATCH",
)
_COUNTS = ("received", "invalid", "new", "updated", "unchanged", "identity_conflict")


def _unique_ingests(ingests: tuple[IngestFacts, ...]) -> tuple[IngestFacts, ...]:
    unique = {}
    for record in ingests:
        if unique.setdefault(record.ingest_id, record) != record:
            raise ValueError("CONFLICTING_INGEST_FACTS")
        if any(getattr(record, name) < 0 for name in _COUNTS) or record.received != (
            record.invalid
            + record.new
            + record.updated
            + record.unchanged
            + record.identity_conflict
        ):
            raise ValueError("INCONSISTENT_INGEST_COUNTS")
    return tuple(unique[key] for key in sorted(unique))


def _coverage(snapshot: Snapshot, plans: tuple[Plan, ...], facts: tuple[IngestFacts, ...]):
    """Count physical providers once, including shared fallback routes."""
    selected = defaultdict(list)
    for plan in plans:
        if plan.selected:
            actual = plan.route.provider_id if plan.route else plan.provider_id
            selected[actual].append(plan)
    loaded = defaultdict(list)
    for item in facts:
        loaded[item.provider_id].append(item)
    stored = {o.route.provider_id for o in snapshot.observations}
    scope = stored | {route.provider_id for route in snapshot.routes}
    outcomes = {}
    warnings = {warning for entry in (*plans, *facts) for warning in entry.warnings}
    # A local stand may have a source outside the production catalogue.
    providers = dict.fromkeys((*_PROVIDERS, *selected, *loaded, *sorted(scope)))
    for provider in providers:
        operations = selected.get(provider, ())
        reads = loaded.get(provider, ())
        if not operations and not reads and provider not in scope:
            outcomes[provider] = "skipped"
            continue
        missing = any(p.reason == "REFRESH" for p in operations) and not reads
        if missing:
            warnings.add("REFRESH_UNCONFIRMED")
        failed = missing or any(r.status != "SUCCEEDED" for r in reads)
        degraded = any(
            w in {"UNAVAILABLE", "BUDGET_EXHAUSTED", "TRUNCATED"}
            or w.startswith("REFRESH_BLOCKED:")
            for p in operations
            for w in p.warnings
        )
        if failed:
            usable = provider in stored or any(r.status in {"SUCCEEDED", "PARTIAL"} for r in reads)
            outcomes[provider] = "degraded" if usable else "failed"
        elif degraded:
            outcomes[provider] = "degraded"
        else:
            outcomes[provider] = "success"

    counts = Counter(outcomes.values())
    if counts["skipped"] == len(providers):
        status, coverage = "BLOCKED", "NONE"
    elif counts["degraded"] + counts["success"] == 0:
        status, coverage = "FAILED", "NONE"
    elif counts["degraded"] or counts["failed"]:
        status, coverage = "PARTIAL", "LIMITED"
    else:
        status = "COMPLETED"
        coverage = (
            "DECLARED_SCOPE"
            if selected
            and scope <= selected.keys()
            and all(p.coverage == "DECLARED_SCOPE" for p in plans if p.selected)
            else "LIMITED"
        )
    return {
        "status": status,
        "coverage": coverage,
        "warnings": sorted(warnings),
        "providers": {name: counts[name] for name in ("skipped", "success", "degraded", "failed")},
        "outcomes": outcomes,
        "plans": [plan.model_dump(mode="json") for plan in plans],
    }


def report(
    snapshot: Snapshot,
    evaluation: Evaluation,
    plans: tuple[Plan, ...],
    ingests: tuple[IngestFacts, ...],
) -> dict:
    facts = _unique_ingests(ingests)
    result = _coverage(snapshot, plans, facts)
    counters = {name: sum(getattr(record, name) for record in facts) for name in _COUNTS}
    rows = {row.observation_id: row for row in snapshot.observations}
    if (
        len(evaluation.evidence) != len(rows)
        or {e.observation_id for e in evaluation.evidence} != rows.keys()
    ):
        raise ValueError("INCOMPLETE_EVIDENCE")
    reasons = dict.fromkeys(_REASONS, 0)
    by_job: dict[UUID, set[str]] = defaultdict(set)
    ages = []
    for item in evaluation.evidence:
        row = rows[item.observation_id]
        if row.job_id != item.job_id:
            raise ValueError("INCONSISTENT_JOB")
        # Local filters may add rejection reasons outside the standard v1 set.
        reasons[item.reason] = reasons.get(item.reason, 0) + 1
        if item.reason == "MATCH":
            by_job[row.job_id].add(row.route.provider_id)
        age = (snapshot.as_of - row.collected_at).total_seconds()
        if age >= 0:
            ages.append(age)
    unique = len(by_job)
    if unique != len(evaluation.results) or by_job.keys() != {
        item.job_id for item in evaluation.results
    }:
        raise ValueError("INCONSISTENT_RESULTS")
    exclusive = {
        p: 0 for p, outcome in result["outcomes"].items() if outcome in ("success", "degraded")
    }
    overlap = 0
    for providers in by_job.values():
        if len(providers) == 1:
            exclusive[next(iter(providers))] += 1
        else:
            overlap += 1
    if rows and reasons["STALE"] == len(rows):
        result["warnings"].append("STALE_ONLY")
    if len(ages) < len(rows):
        result["warnings"].append("FUTURE_OBSERVATION")
    return {
        **result,
        "warnings": sorted(set(result["warnings"])),
        "matching_rule_version": TITLE_VERSION,
        "market_rule_version": MARKET_VERSION,
        "unicode_version": UNICODE_VERSION,
        "snapshot_id": str(snapshot.snapshot_id),
        "as_of": snapshot.as_of.isoformat(),
        "snapshot": len(rows),
        "ingests": [record.model_dump(mode="json") for record in facts],
        "attempts": len({attempt for record in facts for attempt in record.attempts}),
        **counters,
        "normalized": counters["received"] - counters["invalid"],
        "reasons": reasons,
        **reasons,
        "title_hits": reasons["MATCH"] + reasons["EXCLUDED"],
        "unique": unique,
        "duplicates": reasons["MATCH"] - unique,
        "exclusive": exclusive,
        "overlap": overlap,
        "age_seconds": {
            "p50": median(ages) if ages else None,
            "max": max(ages, default=None),
            "unknown": len(rows) - len(ages),
        },
    }

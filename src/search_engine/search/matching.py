"""Evaluate publications independently. Consolidate only after all gates have run."""

from collections import defaultdict
from uuid import UUID

from search_engine.domain.freshness import observation_status
from search_engine.domain.title import TitleMatch, match_title
from search_engine.ports import (
    Evaluation,
    Evidence,
    Observation,
    Query,
    SearchResult,
    Snapshot,
    SnapshotGone,
)


def _priority(row: Observation):
    return (
        not row.authoritative,
        row.priority,
        -row.updated_at.timestamp() if row.updated_at else float("inf"),
        -row.collected_at.timestamp(),
        row.observation_id.int,
    )


def evaluate(query: Query, snapshot: Snapshot) -> Evaluation:
    """The store checks live access at read time. Replays use the original as_of."""
    if snapshot.as_of >= snapshot.expires_at:
        raise SnapshotGone
    rows = snapshot.observations
    closed = {
        row.job_id
        for row in rows
        if row.authoritative and observation_status(row, snapshot.as_of) == "CLOSED"
    }
    evidence: list[Evidence] = []
    matching: dict[UUID, list[Observation]] = defaultdict(list)
    # This cache is discarded at return. It never crosses an owner or snapshot boundary.
    titles: dict[str, TitleMatch] = {}
    fresh_titles: dict[UUID, set[str]] = defaultdict(set)
    seen: set[UUID] = set()
    for row in rows:
        if row.observation_id in seen:
            raise ValueError("DUPLICATE_SNAPSHOT_MEMBER")
        seen.add(row.observation_id)
        reason = "CLOSED" if row.job_id in closed else observation_status(row, snapshot.as_of)
        included = excluded = ()
        if reason == "FRESH":
            result = titles.get(row.job_title)
            if result is None:
                result = match_title(query, row.job_title)
                titles[row.job_title] = result
            fresh_titles[row.job_id].add(result.normalized)
            if not row.job_market:
                reason = "MARKET_UNKNOWN"
            elif query.market not in row.job_market:
                reason = "OTHER_MARKET"
            else:
                included, excluded = result.included, result.excluded
                reason = result.reason
                if reason == "MATCH":
                    matching[row.job_id].append(row)
        evidence.append(
            Evidence(
                observation_id=row.observation_id,
                job_id=row.job_id,
                reason=reason,
                matched_keywords=included,
                excluded_keywords=excluded,
            )
        )

    results = []
    for job in sorted(matching):
        refs = tuple(row.observation_id for row in sorted(matching[job], key=_priority))
        results.append(
            SearchResult(
                job_id=job,
                representative=refs[0],
                references=refs,
                title_conflict=len(fresh_titles[job]) > 1,
            )
        )
    evidence.sort(key=lambda item: item.observation_id.int)
    return Evaluation(evidence=tuple(evidence), results=tuple(results))

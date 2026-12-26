"""Deterministic doubles for use without a database or any provider."""

from contextlib import contextmanager
from datetime import timedelta

from . import Decision, Snapshot, SnapshotGone, restrict_fields


class DenyAll:
    generation = 1

    def check(self, owner, route, operation, at, *, recipient=None, fields=frozenset()):
        return Decision(allowed=False, reason="UNKNOWN")


class EmptyRegistry:
    def describe(self):
        return []

    def plan(self, owner, query, mode, at, policy):
        return ()


class NoNetwork:
    def refresh(self, owner, plans, at, policy):
        return ()


class MemoryStore:
    def __init__(self, observations=()):
        self.observations = tuple(observations)
        self.snapshots = {}

    @contextmanager
    def transaction(self):
        previous = self.snapshots.copy()
        try:
            yield self
        except BaseException:
            self.snapshots = previous
            raise

    def capture(self, owner, routes, at, policy):
        checks = {r: policy.check(owner, r, "search", at) for r in routes}
        routes = tuple(r for r, decision in checks.items() if decision.allowed)
        deadlines = [checks[r].valid_until for r in routes if checks[r].valid_until]
        rows = tuple(
            restrict_fields(o, checks[o.route])
            for o in self.observations
            if o.route in routes and o.retain_until > at
        )
        result = Snapshot(
            owner=owner,
            as_of=at,
            generation=policy.generation,
            expires_at=min([at + timedelta(days=7), *deadlines, *(o.retain_until for o in rows)]),
            observations=rows,
            routes=routes,
        )
        self.snapshots[result.snapshot_id] = result
        return result

    def read(self, owner, snapshot_id, at, policy):
        item = self.snapshots.get(snapshot_id)
        if item is None or item.owner != owner or item.expires_at <= at:
            raise SnapshotGone
        checks = {r: policy.check(owner, r, "search", at) for r in item.routes}
        if not all(d.allowed for d in checks.values()):
            raise SnapshotGone
        rows = tuple(restrict_fields(o, checks[o.route]) for o in item.observations)
        return item.model_copy(update={"observations": rows})

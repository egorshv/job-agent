"""Short-lived worker reads. Delivery must use the full PostgresStore."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock, Timer, current_thread
from time import monotonic
from uuid import UUID

import sqlalchemy as sa

from search_engine.ports import OPTIONAL_FIELDS, Policy, Snapshot, SnapshotGone

from .ingest import route_id
from .snapshots import PostgresStore

# Recheck membership AND row versions without transferring observation bodies.
# xmin changes on updates, even if the keys or membership count stay the same.
_STAMP = sa.text("""
    SELECT h.xmin::text AS revision, h.expires_at, h.member_count, members.*
      FROM snapshot h
      CROSS JOIN LATERAL (
        SELECT count(*) AS present, min(o.retain_until) AS earliest,
               sha256(string_agg(uuid_send(m.observation_id) ||
                                 xidsend(m.xmin) || xidsend(o.xmin),
                                 ''::bytea ORDER BY m.observation_id)) AS versions
          FROM snapshot_member m JOIN observation o USING (owner, observation_id)
         WHERE m.owner = h.owner AND m.snapshot_id = h.snapshot_id
      ) members
     WHERE h.owner = :owner AND h.snapshot_id = :snapshot AND h.expires_at > :at
""")

# Resolve withdrawals after the policy callback, including a closing publication
# that shortened the manifest lifetime while an earlier read was in progress.
_STILL_OPEN = sa.text("""
    SELECT 1 FROM snapshot
     WHERE owner = :owner AND snapshot_id = :snapshot AND xmin::text = :revision
       AND NOT EXISTS (
           SELECT 1 FROM revocation WHERE owner = :owner AND route_id = ANY(:routes)
       )
""")


@dataclass(frozen=True)
class _Entry:
    data: Snapshot
    stamp: sa.Row
    generation: int
    deadline: datetime
    expires: float


def _compact(snapshot):
    # source_key can itself be a URL. Matching only uses the observation UUID.
    omit = dict.fromkeys(OPTIONAL_FIELDS)
    omit.update(namespace="worker", source_key="redacted", identity_keys=(), published_at=None)
    rows = tuple(row.model_copy(update=omit) for row in snapshot.observations)
    return snapshot.model_copy(update={"observations": rows})


class CachedStore(PostgresStore):
    """Coalesce concurrent reads of one immutable manifest. Never reuse authorizations."""

    def __init__(self, engine: sa.Engine):
        super().__init__(engine)
        self._lock = Lock()
        self._slot: _Entry | None = None
        self._timer: Timer | None = None

    def _expire(self):
        with self._lock:
            if self._timer is current_thread():
                self._slot = self._timer = None

    def _stamp(self, owner, snapshot_id, at):
        with self.engine.connect() as conn:
            state = conn.execute(
                _STAMP, {"owner": owner, "snapshot": snapshot_id, "at": at}
            ).one_or_none()
            if (
                not state
                or state.present != state.member_count
                or (state.earliest is not None and state.earliest <= at)
            ):
                raise SnapshotGone
            return state

    def read(self, owner: str, snapshot_id: UUID, at: datetime, policy: Policy) -> Snapshot:
        started = monotonic()
        with self._lock:
            # Every exceptional exit, including DB failure, invalidates this slot.
            entry, self._slot = self._slot, None
            generation = policy.generation
            stamp = self._stamp(owner, snapshot_id, at)
            if (
                entry is None
                or entry.data.owner != owner
                or entry.data.snapshot_id != snapshot_id
                or entry.generation != generation
                or entry.stamp != stamp
                or entry.expires <= monotonic()
                or entry.deadline <= at
            ):
                entry = None
                snapshot = _compact(super().read(owner, snapshot_id, at, policy))
                if self._stamp(owner, snapshot_id, at) != stamp:
                    raise SnapshotGone
            else:
                snapshot = entry.data

            limits = [snapshot.expires_at]
            if stamp.earliest is not None:
                limits.append(stamp.earliest)
            for route in snapshot.routes:
                decision = policy.check(owner, route, "search", at)
                if not decision.allowed or decision.valid_until is None:
                    raise SnapshotGone
                limits.append(decision.valid_until)
            with self.engine.connect() as conn:
                if not conn.scalar(
                    _STILL_OPEN,
                    {
                        "owner": owner,
                        "snapshot": snapshot_id,
                        "revision": stamp.revision,
                        "routes": [route_id(route) for route in snapshot.routes],
                    },
                ):
                    raise SnapshotGone
            deadline = min(limits)
            remaining = (deadline - at).total_seconds() - (monotonic() - started)
            if generation != policy.generation or remaining <= 0:
                raise SnapshotGone

            if entry and entry.deadline <= deadline and entry.expires > monotonic():
                self._slot = entry
            elif entry is None and len(snapshot.observations) <= 20_000:
                if self._timer:
                    self._timer.cancel()
                ttl = min(15.0, remaining)
                self._slot = _Entry(
                    snapshot,
                    stamp,
                    generation,
                    min(deadline, at + timedelta(seconds=15)),
                    monotonic() + ttl,
                )
                self._timer = Timer(ttl, self._expire)
                self._timer.daemon = True
                self._timer.start()
            return snapshot

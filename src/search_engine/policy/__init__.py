"""One checked grant per owner, route, use and recipient. No implicit grants."""

from collections import deque
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from hashlib import sha256
from threading import RLock
from typing import Literal, get_args

from pydantic import AwareDatetime, Field, model_validator

from search_engine.ports import OPTIONAL_FIELDS, Decision, Operation, Record, Route

OPTIONAL = OPTIONAL_FIELDS
BASE_FIELDS = frozenset(
    {
        "source_key",
        "job_title",
        "job_market",
        "market_reason",
        "job_status",
        "collected_at",
        "valid_until",
        "identity_keys",
    }
)


class Grant(Record):
    owner: str = Field(min_length=1)
    route: Route
    operation: Operation
    recipient: str | None = None
    operator: str = Field(min_length=1)
    territory: str = Field(min_length=1)
    purpose: Literal["LOCAL_SEARCH", "LOCAL_DOWNSTREAM"]
    basis: str = ""
    verdict: Literal["ALLOW", "DENY", "UNKNOWN"] = "UNKNOWN"
    start: AwareDatetime
    end: AwareDatetime
    fields: frozenset[str] = BASE_FIELDS

    @model_validator(mode="after")
    def consistent(self):
        for name in (self.owner, self.operator, self.territory, self.recipient):
            if name is not None and (not name.strip() or name != name.strip()):
                raise ValueError("Invalid identity")
        if self.end <= self.start:
            raise ValueError("Invalid grant interval")
        if self.verdict == "ALLOW" and not self.basis.strip():
            raise ValueError("An approved basis is required")
        if self.operation == "deliver":
            if not self.recipient or self.purpose != "LOCAL_DOWNSTREAM":
                raise ValueError("Explicit local recipient required")
        elif self.recipient is not None or self.purpose != "LOCAL_SEARCH":
            raise ValueError("Invalid scope")
        if self.fields - BASE_FIELDS - OPTIONAL:
            raise ValueError("Unknown field")
        return self


class Audit(Record):
    at: AwareDatetime
    subject: str
    provider: str
    channel: str
    revision: str
    operation: str
    reason: str
    generation: int


class Policy:
    """Immutable grants, monotonic revocation during a local process lifetime.

    Production configuration must replay its persistent revocation ledger before use.
    Only closed policies are bootstrapped by default.
    """

    def __init__(
        self,
        grants: Iterable[Grant] = (),
        *,
        operator: str = "local",
        territory: str = "local",
        sink: Callable[[Audit], None] | None = None,
    ):
        self._operator, self._territory = operator, territory
        self._lock = RLock()
        self._generation = 1
        self._grants = {}
        self._revoked = set()
        self.audit = deque(maxlen=4096)
        self._sink = sink or self.audit.append
        for g in grants:
            key = g.owner, g.route, g.operation, g.recipient
            if key in self._grants:
                raise ValueError("Ambiguous grant")
            self._grants[key] = g

    @property
    def synthetic_only(self) -> bool:
        return any(g.basis == "synthetic-v1" for g in self._grants.values())

    @classmethod
    def synthetic(cls, owner: str, routes: Iterable[Route], at: datetime, recipient: str = "agent"):
        """Only for injected test fixtures. No registry or network is enabled here."""
        return cls(
            Grant(
                owner=owner,
                route=route,
                operation=op,
                operator="local",
                territory="local",
                basis="synthetic-v1",
                verdict="ALLOW",
                purpose="LOCAL_DOWNSTREAM" if op == "deliver" else "LOCAL_SEARCH",
                recipient=recipient if op == "deliver" else None,
                fields=BASE_FIELDS | OPTIONAL,
                start=at,
                end=at + timedelta(days=365),
            )
            for route in dict.fromkeys(routes)
            for op in get_args(Operation.__value__)
        )

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def revoke(self, owner: str, route: Route, operation: Operation):
        with self._lock:
            key = owner, route, operation
            if key not in self._revoked:
                self._revoked.add(key)
                self._generation += 1

    def check(
        self,
        owner: str,
        route: Route,
        operation: Operation,
        at: datetime,
        *,
        recipient: str | None = None,
        fields: frozenset[str] = frozenset(),
    ) -> Decision:
        with self._lock:
            g = self._grants.get((owner, route, operation, recipient))
            if (owner, route, operation) in self._revoked:
                reason = "REVOKED"
            elif g is None or g.verdict != "ALLOW":
                reason = g.verdict if g else "UNKNOWN"
            elif self._operator != g.operator or self._territory != g.territory:
                reason = "WRONG_SCOPE"
            elif not g.start <= at < g.end:
                reason = "OUTSIDE_WINDOW"
            elif not (fields | BASE_FIELDS) <= g.fields:
                reason = "FIELD_DENIED"
            else:
                reason = "ALLOW"
            self._sink(
                Audit(
                    at=at,
                    subject=sha256(f"{owner}|{recipient}".encode()).hexdigest()[:16],
                    provider=route.provider_id,
                    channel=route.channel,
                    revision=route.policy_revision,
                    operation=operation,
                    reason=reason,
                    generation=self._generation,
                )
            )
            if reason == "ALLOW":
                return Decision(allowed=True, reason=reason, valid_until=g.end, fields=g.fields)
            return Decision(allowed=False, reason=reason)

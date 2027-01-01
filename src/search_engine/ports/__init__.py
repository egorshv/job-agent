"""Contracts at the module boundaries. All times are aware, all IDs owner-scoped."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

type Market = Literal["RU", "INTERNATIONAL"]
type MarketFilter = Market | Literal["ALL"]
type PublicationHours = Literal[24, 48, 168]
# TG, ROK and the career boards P16–P18 are local only. Delivery v1 still accepts P01–P15.
type Provider = Annotated[str, Field(pattern=r"^(P(0[1-9]|1[0-8])|TG|ROK)$")]
type Channel = Literal["REST", "WEBHOOK", "EMAIL", "XML", "RSS", "HTML", "BROWSER"]
type Operation = Literal["fetch", "process", "store", "search", "deliver"]
type Mode = Literal["auto", "local", "fresh"]
type Status = Literal[
    "QUEUED",
    "PLANNING",
    "WAITING",
    "MATCHING",
    "FINALIZING",
    "COMPLETED",
    "PARTIAL",
    "BLOCKED",
    "FAILED",
    "CANCELLED",
]
type Clock = Callable[[], datetime]


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Query(Record):
    """Normalized terms point back to all corresponding zero-based request indices."""

    market: MarketFilter
    published_within_hours: PublicationHours | None = None
    title_keywords: tuple[str, ...] = Field(min_length=1)
    exclude_keywords: tuple[str, ...] = ()
    title_indices: tuple[tuple[int, ...], ...] = ()
    exclude_indices: tuple[tuple[int, ...], ...] = ()
    warnings: tuple[str, ...] = ()


class InvalidQuery(ValueError):
    def __init__(self, code: str, path: str = ""):
        self.code, self.path = code, path
        super().__init__(code)


class Route(Record):
    provider_id: Provider
    channel: Channel
    policy_revision: str = Field(min_length=1, pattern=r"^\S+$")


class Decision(Record):
    allowed: bool
    reason: str
    valid_until: AwareDatetime | None = None
    fields: frozenset[str] = frozenset()


class Policy(Protocol):
    def check(
        self,
        owner: str,
        route: Route,
        operation: Operation,
        at: datetime,
        *,
        recipient: str | None = None,
        fields: frozenset[str] = frozenset(),
    ) -> Decision: ...

    @property
    def generation(self) -> int: ...


class Plan(Record):
    provider_id: Provider
    route: Route | None = None  # actual provider may differ on fallback
    reason: str
    selected: bool = False
    coverage: Literal["DECLARED_SCOPE", "LIMITED", "NONE"] = "NONE"
    phrases: tuple[str, ...] = ()
    fetch_scope: Literal["all_markets", "week"] | None = None
    warnings: tuple[str, ...] = ()


class Registry(Protocol):
    def describe(self) -> list[dict]: ...
    def plan(
        self, owner: str, query: Query, mode: Mode, at: datetime, policy: Policy
    ) -> tuple[Plan, ...]: ...


class Observation(Record):
    """Canonical publication version after mapping. IDs are assigned by the store."""

    observation_id: UUID = Field(default_factory=uuid4)
    job_id: UUID = Field(default_factory=uuid4)
    route: Route
    source_key: str = Field(min_length=1)
    namespace: str = "default"
    identity_keys: tuple[tuple[str, str], ...] = ()
    job_title: str = Field(min_length=1)
    job_market: tuple[Market, ...]
    market_reason: str = Field(min_length=1)
    # Matching needs the scope even when the worker drops optional display fields.
    eligible_scope: Literal["WORLDWIDE", "LIST"] | None = None
    location_requirements: tuple[str, ...] | None = None
    job_status: Literal["OPEN", "UNKNOWN", "CLOSED"] = "UNKNOWN"
    collected_at: AwareDatetime
    valid_until: AwareDatetime | None = None  # effective freshness boundary
    retain_until: AwareDatetime
    expires_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    published_at: AwareDatetime | None = None
    source_url: str | None = None
    attribution_url: str | None = None
    company_name: str | None = None
    work_format: Literal["REMOTE", "HYBRID", "ONSITE"] | None = None
    relocation_required: bool | None = None
    job_location: str | None = None
    application_url: str | None = None
    job_description: str | None = None
    priority: int = 1  # lower is more authoritative
    authoritative: bool = False
    link_permitted: bool = True


OPTIONAL_FIELDS = frozenset(
    {
        "source_url",
        "company_name",
        "job_description",
        "application_url",
        "attribution_url",
        "work_format",
        "relocation_required",
        "job_location",
        "location_requirements",
    }
)


def restrict_fields(row: Observation, decision: Decision) -> Observation:
    """Never reintroduce a field absent in the original snapshot."""
    if not decision.allowed:
        raise PermissionError("DENIED")
    if OPTIONAL_FIELDS <= decision.fields:
        return row
    return row.model_copy(update={field: None for field in OPTIONAL_FIELDS - decision.fields})


class Snapshot(Record):
    snapshot_id: UUID = Field(default_factory=uuid4)
    owner: str
    as_of: AwareDatetime
    expires_at: AwareDatetime
    observations: tuple[Observation, ...]
    routes: tuple[Route, ...] = ()
    generation: int = 1


class SnapshotGone(Exception):
    """Expired, revoked, or unavailable for replay."""


class SnapshotStore(Protocol):
    def capture(
        self, owner: str, routes: tuple[Route, ...], at: datetime, policy: Policy
    ) -> Snapshot: ...
    def read(self, owner: str, snapshot_id: UUID, at: datetime, policy: Policy) -> Snapshot: ...


class Evidence(Record):
    observation_id: UUID
    job_id: UUID
    reason: Literal[
        "CLOSED",
        "STALE",
        "FRESHNESS_UNKNOWN",
        "DATE_UNKNOWN",
        "OUTSIDE_PERIOD",
        "LOCATION_RESTRICTED",
        "MARKET_UNKNOWN",
        "OTHER_MARKET",
        "NO_INCLUDE",
        "EXCLUDED",
        "MATCH",
    ]
    matched_keywords: tuple[str, ...] = ()
    excluded_keywords: tuple[str, ...] = ()


class SearchResult(Record):
    job_id: UUID
    representative: UUID
    references: tuple[UUID, ...]
    title_conflict: bool = False


class Evaluation(Record):
    evidence: tuple[Evidence, ...]
    results: tuple[SearchResult, ...]


class IngestFacts(Record):
    route: Route | None = None
    ingest_id: UUID = Field(default_factory=uuid4)
    provider_id: Provider
    status: Literal["SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"] = "SUCCEEDED"
    received: int = 0
    invalid: int = 0
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    identity_conflict: int = 0
    attempts: tuple[UUID, ...] = ()
    warnings: tuple[str, ...] = ()


class Ingestion(Protocol):
    def refresh(
        self, owner: str, plans: tuple[Plan, ...], at: datetime, policy: Policy
    ) -> tuple[IngestFacts, ...]: ...


class Engine(Protocol):
    def normalize(self, payload: dict) -> Query: ...
    def evaluate(self, query: Query, snapshot: Snapshot) -> Evaluation: ...
    def report(
        self,
        snapshot: Snapshot,
        evaluation: Evaluation,
        plans: tuple[Plan, ...],
        ingests: tuple[IngestFacts, ...],
    ) -> dict: ...


class UnitOfWork(Protocol):
    def transaction(self) -> AbstractContextManager: ...

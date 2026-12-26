"""Result of a bounded provider read before publication in PostgreSQL."""

from dataclasses import dataclass, field
from uuid import UUID

from search_engine.ports import Observation


@dataclass(frozen=True)
class Batch:
    observations: tuple[Observation, ...] = field(repr=False)
    received: int
    invalid: int
    duplicates: int
    pages: int
    truncated: bool
    warnings: tuple[str, ...]
    attempts: tuple[UUID, ...]
    skipped: int = 0
    cursor: str | None = field(default=None, repr=False)
    replace_feed: bool = False

"""Local delivery permissions, separate from the stand's permission to collect."""

from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, model_validator

from search_engine.bootstrap import now
from search_engine.stand.sources import LIVE, ApprovedAccess, SourceSettings

from .live import LiveError


class DeliveryGrant(ApprovedAccess):
    channel: Literal["HTML", "EMAIL"] | None = None


class _Access(SourceSettings):
    recipient: Literal["hermes-local"]
    sources: dict[str, DeliveryGrant] = Field(min_length=1)

    @model_validator(mode="after")
    def check_routes(self):
        for pid, grant in self.sources.items():
            if pid not in LIVE or (pid == "P13") != (grant.channel is not None):
                raise ValueError("Invalid delivery route")
        return self


def permissions(path: Path, sources: tuple[str, ...]) -> dict[str, DeliveryGrant]:
    """Read afresh so revocation or an invalid replacement closes the entire request."""
    try:
        access = _Access.model_validate_json(path.read_bytes())
        selected = {pid: access.sources[pid] for pid in sources}
    except (OSError, ValidationError, KeyError):
        raise LiveError("LIVE_DENIED") from None
    at = now()
    if any(grant.approved_until <= at for grant in selected.values()):
        raise LiveError("LIVE_DENIED")
    return selected

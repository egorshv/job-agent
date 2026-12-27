"""Approved local grants are configured outside of the source tree.

This loader only supports Himalayas for persisted live ingestion. A transport
or a key is insufficient to opt an account or a feed into the search registry.
"""

from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from search_engine.policy import Grant, Policy
from search_engine.ports import Record


class Permits(Record):
    operator: str = Field(min_length=1)
    territory: str = Field(min_length=1)
    grants: tuple[Grant, ...]
    provider: Literal["P12"] = "P12"
    pages: int = Field(default=1, ge=1, le=5)
    per_minute: int = Field(ge=1, le=60)
    per_day: int = Field(ge=1, le=10000)

    @model_validator(mode="after")
    def check_scope(self):
        if len({g.owner for g in self.grants}) != 1 or len({g.route for g in self.grants}) != 1:
            raise ValueError("Exactly one owner and one route required")
        if any(
            g.route.provider_id != self.provider
            or g.route.channel != "REST"
            or g.basis == "synthetic-v1"
            or g.operator != self.operator
            or g.territory != self.territory
            for g in self.grants
        ):
            raise ValueError("Unsupported grant scope")
        if any(g.operation == "deliver" for g in self.grants):
            raise ValueError("P12 delivery deferred pending EOUT")
        return self

    @property
    def route(self):
        return self.grants[0].route

    def policy(self, sink=None):
        return Policy(self.grants, operator=self.operator, territory=self.territory, sink=sink)


def load_permits(env) -> Permits | None:
    path = env.get("SEARCH_PERMITS_FILE")
    if not path:
        return None
    try:
        scope = Permits.model_validate_json(Path(path).read_bytes())
        if scope.grants[0].owner != env.get("SEARCH_OWNER", "local"):
            raise ValueError
        scope.policy()  # reject duplicates on startup
        return scope
    except (OSError, ValueError):
        raise ValueError("Invalid service grant configuration") from None

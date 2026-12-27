"""Offline Ingestion port for checking physical dispatch, not a live reader."""

from datetime import datetime

from search_engine.ports import IngestFacts, Plan, Policy, Record, Route

from .catalog import CATALOG, Capability


class Read(Record):
    route: Route
    capability: Capability
    phrase: str | None = None


class SyntheticIngestion:
    """Simulate successful empty replies and record each request for assertions."""

    def __init__(self) -> None:
        self.calls: list[Read] = []
        self._capabilities = {
            (manifest.provider_id, endpoint.channel): endpoint.capability
            for manifest in CATALOG
            for endpoint in manifest.endpoints
            if endpoint.capability != "PUSH"
        }

    def refresh(
        self, owner: str, plans: tuple[Plan, ...], at: datetime, policy: Policy
    ) -> tuple[IngestFacts, ...]:
        facts = []
        seen = set()
        for plan in plans:
            route = plan.route
            if not (route and plan.selected and plan.reason == "REFRESH"):
                continue
            capability = self._capabilities.get((route.provider_id, route.channel))
            if not capability or route in seen or route.provider_id != plan.provider_id:
                continue
            seen.add(route)
            phrases = plan.phrases if capability == "SEARCH" else (None,)
            start = len(self.calls)
            for phrase in phrases:
                if not all(
                    policy.check(owner, route, op, at).allowed
                    for op in ("search", "fetch", "process", "store")
                ):
                    break
                self.calls.append(Read(route=route, capability=capability, phrase=phrase))
            if len(self.calls) > start:
                facts.append(IngestFacts(provider_id=route.provider_id, route=route))
        return tuple(facts)

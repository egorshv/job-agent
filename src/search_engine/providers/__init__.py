"""Operator catalogue and query planning. No live integrations are registered by default."""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Literal, Self

from pydantic import AwareDatetime, Field

from search_engine.ports import Market, Mode, Plan, Policy, Query, Record, Route

from .catalog import CAREER_BOARDS, CATALOG, LOCAL_GEEKJOB, LOCAL_REMOTEOK, LOCAL_TELEGRAM, Endpoint


class Subscription(Record):
    """Only trusted, normalized OR terms qualify for a proof of containment."""

    subscription_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    verified_at: AwareDatetime | None = None
    active_from: AwareDatetime | None = None
    market_scope: frozenset[Market] | None = None
    expressions: tuple[str, ...] = ()
    extra_constraints: tuple[str, ...] = ()
    semantics: Literal["UNKNOWN", "TITLE_OR"] = "UNKNOWN"

    def scope(self, query: Query, at: datetime) -> str:
        if self.verified_at is None or self.verified_at > at:
            return "UNKNOWN_SCOPE"
        if self.active_from and self.active_from > at:
            return "OUT_OF_SCOPE"
        if self.market_scope is None:
            return "UNKNOWN_SCOPE"
        if query.market == "ALL":
            return "PARTIAL_SCOPE"
        if query.market not in self.market_scope:
            return "OUT_OF_SCOPE"
        if self.semantics != "TITLE_OR" or not self.expressions:
            return "UNKNOWN_SCOPE"
        # A query may have many matching titles. A wider alert is sufficient
        # only if it includes a whole contiguous phrase of *each* query arm.
        for term in query.title_keywords:
            if not any(f" {expr} " in f" {term} " for expr in self.expressions if expr):
                return "PARTIAL_SCOPE"
        return "PARTIAL_SCOPE" if self.extra_constraints else "WITHIN_SCOPE"


class Availability(Record):
    """A hint for planning only. The transport must still reserve every attempt."""

    health: Literal["READY", "UNAVAILABLE", "INVALID_CONFIG"] = "READY"
    budget_available: bool = True
    fresh_until: AwareDatetime | None = None
    verified_markets: frozenset[Market] | None = None


def _plan_route(
    owner: str,
    query: Query,
    mode: Mode,
    at: datetime,
    policy: Policy,
    route: Route,
    endpoint: Endpoint,
    state: Availability,
    subscription: Subscription | None,
) -> Plan:
    def skip(reason: str) -> Plan:
        return Plan(provider_id=route.provider_id, route=route, reason=reason)

    if state.health == "INVALID_CONFIG":
        return skip("INVALID_CONFIG")
    if (
        query.market != "ALL"
        and state.verified_markets is not None
        and query.market not in state.verified_markets
    ):
        return skip("OTHER_MARKET")
    search = policy.check(owner, route, "search", at)
    if not search.allowed:
        return skip(search.reason)

    gaps = []
    if state.verified_markets is None:
        gaps.append("UNVERIFIED_MARKETS")
    if subscription:
        scope = subscription.scope(query, at)
        if scope == "OUT_OF_SCOPE":
            return skip(scope)
        if scope != "WITHIN_SCOPE":
            gaps.append(scope)
    elif endpoint.capability in ("MAIL", "PUSH"):
        gaps.append("UNKNOWN_SCOPE")

    refresh = mode != "local" and not (
        mode == "auto" and state.fresh_until and state.fresh_until > at
    )
    reason = "LOCAL"
    phrases = ()
    if refresh:
        if endpoint.capability == "PUSH":
            gaps.append("PUSH_ONLY")
        elif state.health != "READY":
            gaps.append(state.health)
        elif not state.budget_available:
            gaps.append("BUDGET_EXHAUSTED")
        else:
            for operation in ("fetch", "process", "store"):
                decision = policy.check(owner, route, operation, at)
                if not decision.allowed:
                    gaps.append(f"REFRESH_BLOCKED:{decision.reason}")
                    break
            else:
                reason = "REFRESH"
                if endpoint.capability == "SEARCH":
                    # No unverified Boolean syntax, negative or geography filters.
                    phrases = tuple(dict.fromkeys(query.title_keywords))
                    gaps.append("NATIVE_RECALL_UNVERIFIED")
    # Only changes to the actual upstream request need a separate cache/cursor.
    fetch_scope = None
    if route.provider_id == "P12" and query.market == "ALL":
        fetch_scope = "all_markets"
    elif route.provider_id in ("TG", "P03") and query.published_within_hours == 168:
        fetch_scope = "week"
    return Plan(
        provider_id=route.provider_id,
        route=route,
        fetch_scope=fetch_scope,
        selected=True,
        reason=reason,
        phrases=phrases,
        coverage="LIMITED" if gaps else "DECLARED_SCOPE",
        warnings=tuple(gaps),
    )


class Registry:
    """Static catalogue, closed by default. Synthetic inputs are opt-in and in memory."""

    def __init__(self) -> None:
        self._catalog = CATALOG
        self._active: dict[tuple[str, str], Route] = {}
        self._subscriptions: dict[Route, Subscription] = {}
        self._availability: dict[Route, Availability] = {}
        self._mirror_hh = False
        self._pilot: Route | None = None

    @classmethod
    def authorized(cls, route: Route) -> Self:
        """Register exactly one P12 pilot. Policy is rechecked per operation."""
        if (route.provider_id, route.channel) != ("P12", "REST"):
            raise ValueError("Unsupported pilot route")
        instance = cls()
        instance._active[(route.provider_id, route.channel)] = route
        instance._pilot = route
        return instance

    @classmethod
    def local_pilot(cls, route: Route) -> Self:
        """The stand has exactly one owner-authorized route per isolated schema."""
        board = CAREER_BOARDS.get(route.provider_id) if route.channel == "REST" else None
        if not board and (route.provider_id, route.channel) not in {
            ("P02", "REST"),
            ("P14", "XML"),
            ("P03", "EMAIL"),
            ("P04", "HTML"),
            ("P13", "HTML"),
            ("P13", "EMAIL"),
            ("TG", "HTML"),
            ("ROK", "REST"),
        }:
            return cls.authorized(route)
        instance = cls()
        if board:
            instance._catalog = (board,)
        elif route.provider_id == "TG":
            instance._catalog = (LOCAL_TELEGRAM,)
        elif route.provider_id == "ROK":
            instance._catalog = (LOCAL_REMOTEOK,)
        elif route.provider_id == "P04":
            instance._catalog = (LOCAL_GEEKJOB,)
        instance._active[(route.provider_id, route.channel)] = route
        instance._pilot = route
        return instance

    @classmethod
    def synthetic(
        cls,
        routes: Iterable[Route],
        *,
        subscriptions: Mapping[Route, Subscription] | None = None,
        availability: Mapping[Route, Availability] | None = None,
        mirror_hh: bool = False,
    ) -> Self:
        instance = cls()
        instance._availability = dict(availability or {})
        for route in routes:
            key = (route.provider_id, route.channel)
            if key in instance._active and instance._active[key] != route:
                instance._availability[instance._active[key]] = Availability(
                    health="INVALID_CONFIG"
                )
                continue
            instance._active[key] = route
        instance._subscriptions = dict(subscriptions or {})
        instance._mirror_hh = mirror_hh
        return instance

    def describe(self) -> list[dict]:
        rows = []
        for manifest in self._catalog:
            paths = []
            for endpoint in manifest.endpoints:
                route = self._active.get((manifest.provider_id, endpoint.channel))
                state = self._availability.get(route, Availability())
                paths.append(
                    {
                        **endpoint.model_dump(mode="json"),
                        "health": state.health if route else "DISABLED",
                        "markets": sorted(state.verified_markets or ()) if route else [],
                        "synthetic": bool(route and route != self._pilot),
                        "pilot": bool(route and route == self._pilot),
                    }
                )
            rows.append(
                {
                    **manifest.model_dump(mode="json"),
                    "endpoints": paths,
                    "production_enabled": False,
                    "review_due": None,
                }
            )
        return rows

    def plan(
        self, owner: str, query: Query, mode: Mode, at: datetime, policy: Policy
    ) -> tuple[Plan, ...]:
        plans = []
        for manifest in self._catalog:
            provider = manifest.provider_id
            if manifest.readiness == "MANUAL_ONLY":
                plans.append(Plan(provider_id=provider, reason="MANUAL_ONLY"))
                continue

            if (
                self._pilot
                and self._pilot.provider_id == provider
                and getattr(policy, "synthetic_only", False)
            ):
                plans.append(Plan(provider_id=provider, reason="SYNTHETIC_ONLY"))
                continue
            active = [
                _plan_route(
                    owner,
                    query,
                    mode,
                    at,
                    policy,
                    route,
                    endpoint,
                    self._availability.get(route, Availability()),
                    self._subscriptions.get(route),
                )
                for endpoint in manifest.endpoints
                if (route := self._active.get((provider, endpoint.channel)))
            ]
            if provider == "P15" and self._mirror_hh and not any(p.selected for p in active):
                # P03 already owns this physical read. No synthetic P15 results or second budget.
                hh = next((p for p in plans if p.provider_id == "P03" and p.selected), None)
                if hh:
                    plans.append(
                        Plan(
                            provider_id=provider,
                            route=hh.route,
                            reason="SHARED_ROUTE",
                            warnings=("P03_EMPLOYER_78638", "MIRROR_IS_PARTIAL"),
                        )
                    )
                    continue
            reason = manifest.limitation if provider == "P02" else "DISABLED"
            plans.extend(active or (Plan(provider_id=provider, reason=reason),))
        return tuple(plans)

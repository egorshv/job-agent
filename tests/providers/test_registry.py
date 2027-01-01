import csv
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from search_engine.ports import Decision, Query, Route
from search_engine.ports.memory import DenyAll
from search_engine.providers import Availability, Registry, Subscription
from search_engine.providers.synthetic import SyntheticIngestion

NOW = datetime(2026, 12, 26, tzinfo=UTC)
QUERY = Query(
    market="RU", title_keywords=("backend engineer", "c++", "c++"), exclude_keywords=("intern",)
)
HR = Route(provider_id="P02", channel="REST", policy_revision="fixture")
HH = Route(provider_id="P03", channel="EMAIL", policy_revision="fixture")
SEARCH = Route(provider_id="P12", channel="REST", policy_revision="fixture")
XML = Route(provider_id="P14", channel="XML", policy_revision="fixture")
PUSH = Route(provider_id="P02", channel="WEBHOOK", policy_revision="fixture")


class FixturePolicy:
    generation = 1

    def __init__(self, blocked=None):
        self.blocked = blocked
        self.operations = []

    def check(self, owner, route, operation, at, **kwargs):
        assert owner == "test" and at == NOW
        self.operations.append((route, operation))
        allowed = operation != self.blocked
        return Decision(allowed=allowed, reason="ALLOW" if allowed else "DENY")


def test_catalogue_agrees_with_inventory_and_never_activates_by_default():
    data = Registry().describe()
    root = Path(__file__).resolve().parents[2]
    with (root / "docs/job-search-engine/capabilities.csv").open(encoding="utf-8-sig") as file:
        matrix = list(csv.DictReader(file))
    assert len(data) == 15
    for item, source in zip(data, matrix[:15], strict=True):
        assert item["provider_id"] == source["Provider ID"]
        assert item["name"] == source["Provider Name"]
        assert item["readiness"] == source["Readiness Status"]
        assert item["fallback"] and item["limitation"] and not item["production_enabled"]
        assert bool(item["endpoints"]) == (item["readiness"] != "MANUAL_ONLY")
        assert all(path["health"] == "DISABLED" for path in item["endpoints"])
    for pid, source in zip(("P16", "P17", "P18"), matrix[15:], strict=True):
        assert pid == source["Provider ID"]
        route = Route(provider_id=pid, channel="REST", policy_revision="local-test")
        (item,) = Registry.local_pilot(route).describe()
        assert item["provider_id"] == pid and item["name"] == source["Provider Name"]
        assert item["readiness"] == source["Readiness Status"]
        assert item["fallback"] and item["limitation"] and not item["production_enabled"]
        (endpoint,) = item["endpoints"]
        assert endpoint["pilot"] and endpoint["health"] == "READY"
        assert endpoint["channel"] == "REST" and endpoint["capability"] == "FEED"
    policy = FixturePolicy()
    plans = Registry().plan("test", QUERY, "fresh", NOW, policy)
    assert sum(plan.reason == "MANUAL_ONLY" for plan in plans) == 8
    assert plans[1].reason == "ORIGIN_ISOLATION_REQUIRED"
    assert not any(plan.selected for plan in plans)
    assert not policy.operations


@pytest.mark.parametrize(
    "name,boards",
    [
        (
            "greenhouse",
            {
                "cloudflare": "Cloudflare",
                "gitlab": "GitLab",
                "grafanalabs": "Grafana Labs",
                "discord": "Discord",
                "canonical": "Canonical",
                "figma": "Figma",
                "anthropic": "Anthropic",
                "reddit": "Reddit",
            },
        ),
        (
            "lever",
            {
                "zoox": "Zoox",
                "palantir": "Palantir Technologies",
                "binance": "Binance",
                "jumpcloud": "JumpCloud",
                "magnetforensics": "Magnet Forensics",
                "finix": "Finix",
                "matchgroup": "Match Group",
                "osaro": "OSARO",
            },
        ),
        (
            "ashby",
            {
                "linear": "Linear",
                "notion": "Notion",
                "supabase": "Supabase",
                "ramp": "Ramp",
                "replit": "Replit",
                "sentry": "Sentry",
                "vanta": "Vanta",
                "perplexity": "Perplexity",
            },
        ),
    ],
)
def test_board_templates_require_only_valid_employers(name, boards):
    from search_engine.stand.sources import CareerAccess

    root = Path(__file__).resolve().parents[2]
    raw = (root / "ops/examples" / f"{name}.json").read_text(encoding="utf-8")
    # BOARD_SKIPPED_N refers to the position in the file. Keep duplicate keys visible too.
    expected_pairs = list(boards.items())
    assert json.loads(raw, object_pairs_hook=list) == [("boards", expected_pairs)]
    assert list(CareerAccess.model_validate_json(raw).boards.items()) == expected_pairs
    for extra in ({"basis": "old"}, {"approved_until": "2030-01-01T00:00:00Z"}, {"url": "x"}):
        with pytest.raises(ValueError):
            CareerAccess.model_validate_json(json.dumps({"boards": boards, **extra}))
    for invalid in (
        {},
        {**boards, "ninth": "Ninth Employer"},
        {"a": "First", "A": "Second"},
        {"alpha": "   "},
        {"a%2fb": "Alpha"},
        {"a": "https://example.org"},
    ):
        with pytest.raises(ValueError):
            CareerAccess.model_validate_json(json.dumps({"boards": invalid}))


def test_remote_board_templates_load_as_distinct_employers(tmp_path, monkeypatch):
    from search_engine.stand import sources

    # BOARD_SKIPPED_N refers to the employer's position in the selected template.
    remote_slugs = {
        "greenhouse": "infaticaltd xntltd memx infuse okx boosta agency enveritas",
        "lever": "xsolla provectus planner5d rws collabora metabase vrchat nibiru",
        "ashby": "everai salmon-group sensor-tower gr8-tech pragmatike railway inferact flipper",
    }
    examples = Path(__file__).resolve().parents[2] / "ops/examples"
    monkeypatch.setattr(sources, "ACCESS", tmp_path)
    slugs, employers = set(), set()
    for suffix in ("", "-remote"):
        for pid, name in (("P16", "greenhouse"), ("P17", "lever"), ("P18", "ashby")):
            raw = (examples / f"{name}{suffix}.json").read_bytes()
            (tmp_path / f"{name}.json").write_bytes(raw)
            boards = sources.configured(pid).boards
            # Check the ordered pairs before a JSON decoder can collapse duplicate keys.
            assert json.loads(raw, object_pairs_hook=list) == [("boards", list(boards.items()))]
            if suffix == "-remote":
                assert list(boards) == remote_slugs[name].split()
            for slug, company in boards.items():
                key = " ".join(company.casefold().split())
                assert slug.casefold() not in slugs
                assert key not in employers
                slugs.add(slug.casefold())
                employers.add(key)


def test_local_uses_only_search_permission_and_returns_all_synthetic_routes():
    registry = Registry.synthetic([HR, HH, SEARCH, XML])
    policy = FixturePolicy(blocked="fetch")
    plans = registry.plan("test", QUERY, "local", NOW, policy)
    assert [plan.route for plan in plans if plan.selected] == [HR, HH, SEARCH, XML]
    assert all(plan.reason == "LOCAL" and not plan.phrases for plan in plans if plan.selected)
    assert all(op == "search" for _, op in policy.operations)
    assert not SyntheticIngestion().refresh("test", plans, NOW, policy)
    assert not any(p.selected for p in registry.plan("test", QUERY, "local", NOW, DenyAll()))


def test_aliased_provider_reads_only_once_and_push_never_polled():
    policy = FixturePolicy()
    registry = Registry.synthetic([PUSH, HH, SEARCH, XML], mirror_hh=True)
    plans = registry.plan("test", QUERY, "fresh", NOW, policy)
    assert "PUSH_ONLY" in plans[1].warnings
    assert plans[14].reason == "SHARED_ROUTE" and plans[14].route == HH and not plans[14].selected
    assert plans[11].phrases == ("backend engineer", "c++")
    assert plans[11].coverage == "LIMITED"
    adapter = SyntheticIngestion()
    facts = adapter.refresh("test", plans, NOW, policy)
    assert [fact.provider_id for fact in facts] == ["P03", "P12", "P14"]
    assert [(read.capability, read.phrase) for read in adapter.calls] == [
        ("MAIL", None),
        ("SEARCH", "backend engineer"),
        ("SEARCH", "c++"),
        ("FEED", None),
    ]
    assert not adapter.refresh("test", plans, NOW, DenyAll())
    assert len(adapter.calls) == 4


@pytest.mark.parametrize("operation", ["fetch", "process", "store"])
def test_failed_refresh_check_limits_to_local(operation):
    policy = FixturePolicy(blocked=operation)
    plan = Registry.synthetic([HH]).plan("test", QUERY, "fresh", NOW, policy)[2]
    assert plan.selected and plan.reason == "LOCAL"
    assert "REFRESH_BLOCKED:DENY" in plan.warnings


@pytest.mark.parametrize(
    ("updates", "expected"),
    [
        ({"expressions": ("senior python remote",)}, "PARTIAL_SCOPE"),
        ({"expressions": ("backend", "c")}, "PARTIAL_SCOPE"),
        ({"extra_constraints": ("senior",)}, "PARTIAL_SCOPE"),
        ({"semantics": "UNKNOWN"}, "UNKNOWN_SCOPE"),
        ({"verified_at": None, "market_scope": {"INTERNATIONAL"}}, "UNKNOWN_SCOPE"),
        ({"market_scope": {"INTERNATIONAL"}}, "OUT_OF_SCOPE"),
        ({"active_from": NOW + timedelta(hours=1)}, "OUT_OF_SCOPE"),
        ({}, "WITHIN_SCOPE"),
    ],
)
def test_subscription_proof_only_narrows_on_verified_evidence(updates, expected):
    config = {
        "subscription_id": "private-id",
        "revision": "v1",
        "verified_at": NOW,
        "market_scope": {"RU"},
        "expressions": ("backend", "c++"),
        "semantics": "TITLE_OR",
    }
    subscription = Subscription(**(config | updates))
    assert subscription.scope(QUERY, NOW) == expected
    registry = Registry.synthetic(
        [HH],
        subscriptions={HH: subscription},
        availability={HH: Availability(verified_markets={"RU"})},
    )
    assert "private-id" not in json.dumps(registry.describe())
    plan = registry.plan("test", QUERY, "fresh", NOW, FixturePolicy())[2]
    if expected == "OUT_OF_SCOPE":
        assert not plan.selected and plan.reason == expected
    elif expected == "WITHIN_SCOPE":
        assert plan.selected and plan.coverage == "DECLARED_SCOPE"
    else:
        assert plan.selected and plan.coverage == "LIMITED" and expected in plan.warnings


def test_auto_freshness_budget_and_invalid_config_isolation():
    registry = Registry.synthetic(
        [HR, HH, XML, SEARCH, HR.model_copy(update={"policy_revision": "conflict"})],
        availability={
            HH: Availability(fresh_until=NOW + timedelta(seconds=1)),
            XML: Availability(verified_markets={"INTERNATIONAL"}),
            SEARCH: Availability(budget_available=False),
        },
    )
    plans = registry.plan("test", QUERY, "auto", NOW, FixturePolicy())
    assert plans[1].reason == "INVALID_CONFIG" and not plans[1].selected
    assert plans[2].reason == "LOCAL" and plans[2].selected
    assert plans[13].reason == "OTHER_MARKET" and not plans[13].selected
    assert "BUDGET_EXHAUSTED" in plans[11].warnings and plans[11].reason == "LOCAL"
    fresh = registry.plan("test", QUERY, "fresh", NOW, FixturePolicy())
    assert fresh[2].reason == "REFRESH"


def test_live_registry_is_p12_only_and_still_checked_per_request():
    from search_engine.policy import Policy
    from search_engine.transport.http import Fault, Http

    with pytest.raises(ValueError, match="Unsupported pilot"):
        Registry.authorized(XML)
    registry = Registry.authorized(SEARCH)
    api, rss = registry.describe()[11]["endpoints"]
    assert api["pilot"] and not api["synthetic"] and not rss["pilot"]
    assert not any(p.selected for p in registry.plan("test", QUERY, "fresh", NOW, DenyAll()))
    policy = Policy.synthetic("test", (SEARCH,), NOW)
    assert registry.plan("test", QUERY, "fresh", NOW, policy)[11].reason == "SYNTHETIC_ONLY"
    with pytest.raises(Fault, match="SYNTHETIC_ONLY"):
        Http("test", SEARCH, policy, lambda: NOW, lambda _: True)
    approved = registry.plan("test", QUERY, "fresh", NOW, FixturePolicy())
    assert [p.provider_id for p in approved if p.selected] == ["P12"]
    assert approved[11].coverage == "LIMITED"

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from search_engine.domain.freshness import (
    DAILY_DIGEST,
    FOUR_HOUR_FEED,
    SIX_HOUR_XML,
    FreshnessInput,
    calculate_freshness,
    observation_status,
)
from search_engine.domain.market import GeoEvidence, classify
from search_engine.ports import Observation, Route


def fact(kind, *countries):
    return GeoEvidence(kind=kind, field="locationRestrictions", countries=countries)


@pytest.mark.parametrize(
    ("evidence", "markets", "reason"),
    [
        ((fact("HIRING", "RU"),), ("RU",), "HIRING"),
        ((fact("WORKSITE", "GE"),), ("INTERNATIONAL",), "WORKSITE"),
        ((fact("RESIDENCE", "PL"),), (), "NO_EVIDENCE"),
        ((fact("HIRING", "PL"),), ("INTERNATIONAL",), "HIRING"),
        ((fact("WORLDWIDE"),), ("INTERNATIONAL",), "WORLDWIDE"),
        ((fact("HIRING", "KZ", "RU"),), ("RU", "INTERNATIONAL"), "HIRING"),
        ((), (), "NO_EVIDENCE"),
        ((fact("HIRING", "PL"), fact("HIRING", "RU")), (), "CONFLICT"),
        ((fact("HIRING", "RU"), fact("CONFLICT")), (), "CONFLICT"),
        ((fact("HIRING", "RU"), fact("WORKSITE", "DE")), ("RU",), "HIRING"),
        ((fact("WORLDWIDE"), fact("RESIDENCE", "PL")), (), "CONFLICT"),
    ],
)
def test_market_v1(evidence, markets, reason):
    decision = classify(evidence)
    assert decision.markets == markets
    assert decision.reason.startswith("market-v1:" + reason)
    if evidence:
        assert decision.reason.endswith(":locationRestrictions")
    assert decision == classify(tuple(reversed(evidence)))


def test_eligibility_does_not_determine_hiring_market():
    d = classify((fact("HIRING", "RU"), fact("RESIDENCE", "PL")))
    assert d.markets == ("RU",) and d.eligible_countries == ("PL",)
    assert classify(()).eligible_scope is None
    assert classify((fact("WORLDWIDE"),)).eligible_scope == "WORLDWIDE"


@pytest.mark.parametrize(
    ("kind", "country"), [("RESIDENCE", "ZZ"), ("HIRING", ""), ("WORLDWIDE", "RU")]
)
def test_bad_geo_proof(kind, country):
    with pytest.raises(ValidationError):
        fact(kind, country)


NOW = datetime(2026, 1, 1, tzinfo=UTC)
LATER = NOW + timedelta(days=7)
ONE = timedelta(microseconds=1)


def facts(**changes):
    values = {
        "observed_at": NOW,
        "retain_until": LATER,
        "policy_until": LATER,
        "job_status": "UNKNOWN",
        "max_age": FOUR_HOUR_FEED,
    }
    return FreshnessInput(**(values | changes))


@pytest.mark.parametrize("max_age", [FOUR_HOUR_FEED, SIX_HOUR_XML, DAILY_DIGEST])
@pytest.mark.parametrize("status", ["OPEN", "UNKNOWN"])
def test_deadline_is_exclusive(max_age, status):
    data = facts(job_status=status, max_age=max_age)
    until = NOW + max_age
    assert calculate_freshness(data, until - ONE).status == "FRESH"
    for at in (until, until + ONE):
        value = calculate_freshness(data, at)
        assert value.status == "STALE" and value.valid_until == until


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"job_status": "CLOSED"}, "CLOSED"),
        ({"expires_at": NOW}, "CLOSED"),
        ({"require_open": True}, "FRESHNESS_UNKNOWN"),
        ({"require_open": True, "job_status": "OPEN"}, "FRESHNESS_UNKNOWN"),
        ({"observed_at": None}, "FRESHNESS_UNKNOWN"),
        ({"observed_at": NOW + ONE}, "FRESHNESS_UNKNOWN"),
        ({"policy_until": None}, "FRESHNESS_UNKNOWN"),
        ({"max_age": None}, "FRESHNESS_UNKNOWN"),
        ({"policy_until": NOW}, "STALE"),
        ({"retain_until": NOW}, "STALE"),
    ],
)
def test_absent_or_expired_proof(changes, status):
    assert calculate_freshness(facts(**changes), NOW).status == status


def test_status_boundary_and_delivery():
    data = facts(
        job_status="OPEN",
        require_open=True,
        status_checked_at=NOW,
        status_max_age=timedelta(hours=1),
        expires_at=NOW + timedelta(hours=3),
    )
    decision = calculate_freshness(data, NOW)
    assert decision.valid_until == NOW + timedelta(hours=1)
    row = Observation(
        route=Route(provider_id="P12", channel="REST", policy_revision="v1"),
        source_key="A",
        job_title="Developer",
        job_market=("RU",),
        market_reason="HIRING",
        job_status="OPEN",
        collected_at=NOW,
        expires_at=data.expires_at,
        valid_until=decision.valid_until,
        retain_until=LATER,
    )
    for at, status in [
        (NOW, "FRESH"),
        (decision.valid_until, "STALE"),
        (data.expires_at, "CLOSED"),
    ]:
        assert observation_status(row, at) == calculate_freshness(data, at).status == status

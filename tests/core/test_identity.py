from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from search_engine.domain.identity import (
    UrlProfile,
    candidate_fingerprint,
    decide_identity,
    public_link,
    publication_key,
    revision,
    verified_keys,
)
from search_engine.ports import Observation, Route

PROFILE = UrlProfile(
    "jobs.example.org",
    r"/Jobs/[A-Za-z0-9]+",
    query_keys=frozenset({"lang", "ref"}),
    tracking_keys=frozenset({"utm_source"}),
    drop_fragment=True,
)
BASE = "https://jobs.example.org/Jobs/A42"


def test_comparison_url_preserves_significant_parts_and_attribution():
    raw = "HTTPS://JOBS.EXAMPLE.ORG:443/Jobs/A42?ref=2&utm_source=camp&lang=en%2Dus#apply"
    link = public_link(raw, PROFILE)
    assert link.original == raw
    assert link.comparison == BASE + "?ref=2&lang=en%2Dus"
    assert publication_key("0001", link) == "id:0001"
    assert publication_key(None, link) == "url:" + link.comparison
    with pytest.raises(ValueError, match="NO_LOCATOR"):
        publication_key(None, None)


def test_fragment_routes_differentiate_jobs_and_query_keys_are_required():
    profile = UrlProfile("jobs.example.org", r"/", fragment_route=r"/jobs/\d+")
    url = "https://jobs.example.org/#/jobs/"
    assert public_link(url + "1", profile).comparison != public_link(url + "2", profile).comparison
    profile = replace(PROFILE, required_keys=frozenset({"ref"}))
    assert public_link(BASE + "?ref=123", profile).comparison.endswith("ref=123")
    for suffix in ("", "?ref=", "?ref=1&ref=2"):
        with pytest.raises(ValueError):
            public_link(BASE + suffix, profile)


@pytest.mark.parametrize(
    "url",
    [
        BASE + "?token=private",
        BASE + "?utm_source=somebody%40example.org",
        BASE + "?ref=a&recipient=b",
        BASE + "?ref=1#access_token=hidden",
        BASE + "?ref=a%0ab",
        BASE.replace("https:", "http:"),
        BASE.replace("/Jobs", "/jobs"),
        BASE.replace("jobs.example.org", "invalid.example.org"),
        BASE.replace("/A42", ""),
        BASE.replace("//", "//user:password@"),
        BASE.replace(".org/", ".org:8443/"),
    ],
)
def test_unreviewed_or_private_url_is_not_an_identity(url):
    with pytest.raises(ValueError):
        public_link(url, PROFILE)


def test_weak_pair_is_separate_even_with_identical_title_and_employer():
    a = candidate_fingerprint("ACME", "Lead Python", ("RU", "GE"), date(2026, 1, 1))
    b = candidate_fingerprint("acme", "Lead_Python", ("GE", "RU"), date(2026, 1, 1))
    assert a == b
    keys = verified_keys("acme", ats="x", requisition="001")
    other = verified_keys("acme", ats="x", requisition="002")
    job = uuid4()
    bindings = {keys[0]: job}
    by_job = {job: dict(keys)}
    for unconfirmed in ((), other):
        assert decide_identity(unconfirmed, bindings, by_job).action == "NEW"
    changed = decide_identity(other, bindings, by_job, previous_id=job)
    assert changed.action == "CONFLICT" and changed.job_id is None


def test_cross_site_common_key_and_conflicts_are_order_independent():
    job, other = uuid4(), uuid4()
    keys = verified_keys("acme", ats="x", requisition="42", link=public_link(BASE, PROFILE))
    for pair in (keys, tuple(reversed(keys))):
        for key in pair:
            # Title changes cannot affect identity. Only confirmed keys are inputs.
            decision = decide_identity(pair, {key: job}, {job: dict([key])})
            assert decision.action == "LINK" and decision.job_id == job
        assert decide_identity(pair, {pair[0]: job, pair[1]: other}, {}).action == "CONFLICT"
        assert decide_identity(pair, {pair[0]: job}, {}, previous_id=other).action == "CONFLICT"
        assert (
            decide_identity(pair, {pair[0]: job}, {}, revoked=frozenset({pair[0]})).action
            == "REVIEW"
        )
    old_key, shared_url = keys
    new_ats = (old_key[0], "new")
    db = {job: dict(keys)}
    assert decide_identity((new_ats, shared_url), {shared_url: job}, db).action == "CONFLICT"
    assert decide_identity((old_key, new_ats), {}, {}).action == "CONFLICT"


def test_new_requisition_and_history():
    dt = datetime(2026, 1, 1, tzinfo=UTC)
    row = Observation(
        route=Route(provider_id="P03", channel="EMAIL", policy_revision="v1"),
        source_key="001",
        job_title="A",
        job_market=("RU",),
        market_reason="HIRING",
        collected_at=dt,
        retain_until=dt + timedelta(days=7),
    )
    b = row.model_copy(update={"job_title": "B", "collected_at": dt + timedelta(hours=1)})
    a2 = row.model_copy(update={"collected_at": dt + timedelta(hours=2)})
    assert revision(row, b, unchanged=False) == revision(b, a2, unchanged=False) == "UPDATED"
    assert revision(a2, b, unchanged=False) == "REVIEW"
    assert revision(row, a2, unchanged=True) == "UNCHANGED"
    closed = row.model_copy(update={"job_status": "CLOSED"})
    assert revision(closed, b, unchanged=False) == "REVIEW"
    assert (
        revision(closed, b.model_copy(update={"job_status": "OPEN"}), unchanged=False) == "UPDATED"
    )


def test_unversioned_late_closure_cannot_undo_later_confirmation():
    at = datetime(2026, 1, 1, tzinfo=UTC)
    latest = Observation(
        route=Route(provider_id="P12", channel="REST", policy_revision="1"),
        source_key="42",
        job_title="A",
        job_market=("RU",),
        market_reason="HIRING",
        job_status="OPEN",
        updated_at=at,
        collected_at=at + timedelta(hours=3),
        retain_until=at + timedelta(days=1),
    )
    late = latest.model_copy(
        update={"collected_at": at + timedelta(hours=2), "job_status": "CLOSED", "updated_at": None}
    )
    assert revision(latest, late, unchanged=False) == "REVIEW"
    assert (
        revision(
            latest,
            late.model_copy(update={"collected_at": at + timedelta(hours=4)}),
            unchanged=False,
        )
        == "UPDATED"
    )

"""Owner-scoped identity decisions. Delivery/message IDs never enter job keys."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import Literal
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import UUID

from search_engine.domain.title import normalize_title
from search_engine.ports import Observation

type Key = tuple[str, str]


@dataclass(frozen=True, slots=True)
class UrlProfile:
    """Trusted adapter rules for a verified detail page, never a search or apply form."""

    host: str
    detail_path: str  # full-match pattern; evaluated against the encoded, case-sensitive path
    query_keys: frozenset[str] = frozenset()
    tracking_keys: frozenset[str] = frozenset()
    required_keys: frozenset[str] = frozenset()
    fragment_route: str | None = None  # full-match pattern for hash routing
    drop_fragment: bool = False
    port: int = 443


@dataclass(frozen=True, slots=True)
class PublicLink:
    comparison: str
    original: str


def public_link(url: str, profile: UrlProfile) -> PublicLink:
    """Preserve the exact attribution separately. Reject unreviewed URLs without fetching."""
    decoded = unquote(url, errors="strict")
    if (
        re.search(r"[\s\\\x00-\x1f\x7f]", url)
        or "@" in decoded
        or re.search(
            r"[\\\x00-\x1f\x7f]|(?:^|[?&#;/])(?:[a-z0-9_.-]*token|signature|sig|auth|key|email|x-amz-[a-z0-9-]+)=",
            decoded,
            re.IGNORECASE,
        )
    ):
        raise ValueError("PRIVATE_OR_INVALID_URL")
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.hostname != profile.host.lower()
        or (parts.port if parts.port is not None else 443) != profile.port
        or not re.fullmatch(profile.detail_path, parts.path)
    ):
        raise ValueError("UNVERIFIED_URL")
    netloc = parts.hostname if profile.port == 443 else f"{parts.hostname}:{profile.port}"
    seen = set()
    retained = []
    for pair in parts.query.split("&") if parts.query else ():
        key, _, value = pair.partition("=")
        if key in profile.tracking_keys and key not in profile.query_keys:
            continue
        if key not in profile.query_keys or (
            key in profile.required_keys and (not value or key in seen)
        ):
            raise ValueError("UNVERIFIED_QUERY")
        seen.add(key)
        retained.append(pair)
    if not seen.issuperset(profile.required_keys):
        raise ValueError("MISSING_JOB_KEY")
    fragment = parts.fragment
    if profile.fragment_route:
        if not re.fullmatch(profile.fragment_route, fragment):
            raise ValueError("UNVERIFIED_FRAGMENT")
    elif profile.drop_fragment:
        fragment = ""
    elif fragment:
        raise ValueError("UNVERIFIED_FRAGMENT")
    return PublicLink(urlunsplit(("https", netloc, parts.path, "&".join(retained), fragment)), url)


def publication_key(external_id: str | None, link: PublicLink | None) -> str:
    if external_id and external_id.strip():
        return f"id:{external_id}"
    if link:
        return f"url:{link.comparison}"
    raise ValueError("NO_LOCATOR")


def verified_keys(
    employer: str,
    *,
    ats: str | None = None,
    requisition: str | None = None,
    link: PublicLink | None = None,
) -> tuple[Key, ...]:
    """Accept only employer and ATS identifiers already verified by the adapter."""
    if not employer.strip() or ":" in employer:
        raise ValueError("INVALID_EMPLOYER")
    keys = []
    if ats is not None or requisition is not None:
        if not ats or ":" in ats or not ats.strip() or not requisition or not requisition.strip():
            raise ValueError("INCOMPLETE_REQUISITION")
        keys.append((f"ats:{employer}:{ats}", requisition))
    if link:
        keys.append((f"url:{employer}", link.comparison))
    return tuple(keys)


def candidate_fingerprint(
    company: str, title: str, countries: tuple[str, ...], period: date
) -> str:
    """For authorized pair review only. Never assign this digest as an identity key."""
    features = [
        "candidate-v1",
        normalize_title(company),
        normalize_title(title),
        sorted(set(countries)),
        period.isoformat(),
    ]
    return sha256(json.dumps(features, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class IdentityDecision:
    action: Literal["NEW", "LINK", "CONFLICT", "REVIEW"]
    job_id: UUID | None
    reason: str


def decide_identity(
    keys: tuple[Key, ...],
    bindings: Mapping[Key, UUID],
    existing: Mapping[UUID, Mapping[str, str]],
    *,
    previous_id: UUID | None = None,
    candidate_id: UUID | None = None,
    revoked: frozenset[Key] = frozenset(),
) -> IdentityDecision:
    """Read both maps inside one locked owner partition. Never pick an arbitrary winner."""
    if not revoked.isdisjoint(keys):
        return IdentityDecision("REVIEW", None, "REVOKED_KEY")
    if any(not ns.strip() or not ext.strip() for ns, ext in keys):
        return IdentityDecision("CONFLICT", None, "EMPTY_KEY")
    if len(dict(keys)) != len(set(keys)):
        return IdentityDecision("CONFLICT", None, "CONTRADICTORY_KEYS")
    targets = {bindings[key] for key in keys if key in bindings}
    if previous_id is not None:
        targets.add(previous_id)
    if len(targets) > 1:
        return IdentityDecision("CONFLICT", None, "MULTIPLE_TARGETS")
    target = next(iter(targets), candidate_id)
    if target is not None:
        known = existing.get(target, {})
        if any(known.get(ns, ext) != ext for ns, ext in keys):
            return IdentityDecision("CONFLICT", None, "CHANGED_REQUISITION")
    if not targets:
        return IdentityDecision("NEW", candidate_id, "NEW_PUBLICATION")
    return IdentityDecision("LINK", target, "PUBLICATION" if previous_id else "STRONG_KEY")


def revision(
    previous: Observation, incoming: Observation, *, unchanged: bool
) -> Literal["UNCHANGED", "REVIEW", "UPDATED"]:
    """Only compare with the current version. A → B → A is two updates."""
    if unchanged:
        return "UNCHANGED"
    # A previous source update may precede a later confirmation of its state.
    # Without an incoming source clock we must order by the last real observation.
    if incoming.updated_at is None:
        if incoming.collected_at <= previous.collected_at:
            return "REVIEW"
    elif incoming.updated_at <= (previous.updated_at or previous.collected_at):
        return "REVIEW"
    if previous.job_status == "CLOSED" and incoming.job_status == "UNKNOWN":
        return "REVIEW"
    return "UPDATED"

"""Bounded public API connectivity check. No database or application secrets."""

import argparse
import json
from datetime import timedelta

from search_engine.bootstrap import now
from search_engine.policy import BASE_FIELDS, OPTIONAL, Grant, Policy
from search_engine.ports import Route
from search_engine.transport.http import Fault, Http


def probe(*, transport=None):
    """One public search page, no retries, status calls, delivery or durable storage."""
    from search_engine.providers.himalayas import Himalayas

    route = Route(provider_id="P12", channel="REST", policy_revision="public-check-1")
    start = now()
    policy = Policy(
        Grant(
            owner="probe",
            route=route,
            operation=action,
            operator="local",
            territory="local",
            purpose="LOCAL_SEARCH",
            basis="Himalayas §113, one in-memory check",
            verdict="ALLOW",
            start=start,
            end=start + timedelta(minutes=1),
            fields=BASE_FIELDS | OPTIONAL,
        )
        for action in ("fetch", "process", "store", "search")
    )
    remaining = 1

    def reserve(units):
        nonlocal remaining
        if not 0 < units <= remaining:
            return False
        remaining -= units
        return True

    result = {"provider": "P12", "credit": "https://himalayas.app", "persistent": False}
    try:
        with Http("probe", route, policy, now, reserve, transport=transport, retries=0) as http:
            batch = Himalayas(http, max_pages=1, verify_status=False).search(("python",))
        return result | {
            "received": batch.received,
            "invalid": batch.invalid,
            "mapped": len(batch.observations),
            "international": sum("INTERNATIONAL" in o.job_market for o in batch.observations),
            "attempts": 1 - remaining,
            "status": "OK" if batch.invalid == 0 else "CHECK_MAPPING",
        }
    except Fault as fault:
        return result | {
            "status": fault.code,
            "http_status": fault.status,
            "attempts": 1 - remaining,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--public-read",
        action="store_true",
        required=True,
        help="Request exactly one public search page from Himalayas",
    )
    parser.parse_args()
    response = probe()
    print(json.dumps(response, sort_keys=True))
    raise SystemExit(0 if response["status"] == "OK" else 1)

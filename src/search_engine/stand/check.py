"""Black-box smoke check through the local HTTP server. Never print listings."""

import argparse
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from search_engine.domain.title import normalize_title
from search_engine.providers.local_jobs import valid_listing
from search_engine.stand.sources import LIVE, MAX_HIRIFY_TERMS, MAX_LIVE_TERMS

BY_NAME = {spec.key: pid for pid, spec in LIVE.items()}


def api(path, body=None):
    req = Request(
        "http://127.0.0.1:8765/api/" + path,
        data=json.dumps(body).encode() if body else None,
        headers={"X-Search-Stand": "1", "Content-Type": "application/json"},
    )
    with urlopen(req, timeout=8) as response:
        return json.load(response)


def check(live=False, provider="P12", terms=None, market=None):
    mode = "live" if live else "demo"
    prefix = mode + "/runs"
    if live:
        spec = LIVE[provider]
        terms = terms or spec.terms
        query = {
            "market": market or spec.market,
            "title_keywords": list(terms),
            ("public_read" if provider == "P12" else "private_read"): True,
            "sources": [provider],
        }
    else:
        settings = api("settings")
        query = dict(settings["cases"]["A"], sources=list(settings["sources"]))
    path = api(prefix, query)["path"]
    deadline = time.monotonic() + 110
    while time.monotonic() < deadline:
        data = api(path)
        if data["status"] in {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED", "BLOCKED"}:
            break
        time.sleep(0.35)
    else:
        return {"mode": mode, "status": "TIMEOUT", "ok": False}

    stats = data.get("stats", {})
    items = data.get("items", [])
    ok = bool(data["mode"] == mode and items and len(items) == stats.get("unique"))
    if live:
        ok = (
            ok
            and data["source"] == provider
            and stats["attempts"] >= (2 if provider == "P12" else 1)
            and stats["verified_now"] >= 1
            and all(
                row["sources"] == [provider]
                and valid_listing(provider, row["url"], row["attribution"])
                and row["status"] == ("LISTED" if provider != "P12" else "OPEN")
                and set(row["matched"]).intersection(normalize_title(term) for term in terms)
                for row in items
            )
        )
    else:
        ok = (
            ok
            and stats["attempts"] == 0
            and stats["duplicates"] == 1
            and len(items) == 1
            and (items[0]["sources"] == ["P03", "P14"])
        )
    return {
        "ok": ok,
        "mode": mode,
        "source": LIVE[provider].key if live else "synthetic",
        **({"channel": data["channel"]} if "channel" in data else {}),
        **({"window_days": stats["window_days"]} if "window_days" in stats else {}),
        "status": data["status"],
        "warnings": data["warnings"],
        "attempts": stats.get("attempts", 0),
        "received": stats.get("received", 0),
        "unique": len(items),
        "unknown_market": stats.get("reasons", {}).get("MARKET_UNKNOWN", 0),
        "unknown_market_matches": len(data.get("unknown_market_items", [])),
        "location_restricted": len(data.get("location_restricted_items", [])),
        "no_keyword": stats.get("reasons", {}).get("NO_INCLUDE", 0),
        "verified_now": stats.get("verified_now", 0),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live",
        nargs="?",
        const="himalayas",
        choices=sorted(BY_NAME),
        help="Check one configured source (default with --live: himalayas)",
    )
    parser.add_argument(
        "--term",
        action="append",
        help=f"Live title phrase (up to {MAX_LIVE_TERMS}, or {MAX_HIRIFY_TERMS} for Hirify)",
    )
    selectable = ", ".join(spec.key for spec in LIVE.values() if spec.selectable_market)
    parser.add_argument(
        "--market", choices=("ALL", "RU", "INTERNATIONAL"),
        help=f"Market for Live sources ({selectable})"
    )
    args = parser.parse_args()
    if args.market and not (args.live and LIVE[BY_NAME[args.live]].selectable_market):
        parser.error(f"--market requires --live with one of {selectable}")
    limit = MAX_HIRIFY_TERMS if args.live == "hirify" else MAX_LIVE_TERMS
    if args.term and (not args.live or len(args.term) > limit):
        parser.error(f"--term requires --live and accepts up to {limit} phrases")
    try:
        result = check(bool(args.live), BY_NAME.get(args.live, "P12"), args.term, args.market)
    except HTTPError as error:
        try:
            status = json.load(error)["code"]
        except (ValueError, KeyError, TypeError):
            status = "HTTP_ERROR"
        result = {"ok": False, "status": status, "source": args.live}
    except (URLError, TimeoutError, ValueError):
        result = {"ok": False, "status": "STAND_UNAVAILABLE"}
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["ok"] else 1)

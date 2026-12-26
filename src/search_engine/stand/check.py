"""Black-box smoke check through the local HTTP server. Never print listings."""

import argparse
import json
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def api(path, body=None):
    req = Request(
        "http://127.0.0.1:8765/api/" + path,
        data=json.dumps(body).encode() if body else None,
        headers={"X-Search-Stand": "1", "Content-Type": "application/json"},
    )
    with urlopen(req, timeout=8) as response:
        return json.load(response)


def check(live=False):
    mode = "live" if live else "demo"
    prefix = mode + "/runs"
    if live:
        query = {
            "market": "INTERNATIONAL",
            "title_keywords": ["Engineer"],
            "public_read": True,
            "sources": ["P12"],
        }
    else:
        settings = api("settings")
        query = dict(settings["cases"]["A"], sources=list(settings["sources"]))
    path = prefix + "/" + api(prefix, query)["id"]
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
            and stats["attempts"] >= 2
            and stats["verified_now"] >= 1
            and all(
                row["sources"] == ["P12"]
                and row["attribution"] == "https://himalayas.app"
                and urlsplit(row["url"]).hostname == "himalayas.app"
                and urlsplit(row["url"]).query == "utm_source=api"
                and row["status"] == "OPEN"
                and "engineer" in row["matched"]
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
        "status": data["status"],
        "warnings": data["warnings"],
        "attempts": stats.get("attempts", 0),
        "received": stats.get("received", 0),
        "unique": len(items),
        "verified_now": stats.get("verified_now", 0),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Query the public Himalayas API")
    args = parser.parse_args()
    try:
        result = check(args.live)
    except (URLError, TimeoutError, ValueError):
        result = {"ok": False, "status": "STAND_UNAVAILABLE"}
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["ok"] else 1)

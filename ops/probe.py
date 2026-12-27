"""Read-only readiness check or an explicit synthetic local search for the isolated stack."""

import argparse
import http.client
import json
import os
import ssl
import time
from pathlib import Path
from uuid import UUID

ROOT = Path(os.environ["SE_SECRETS"])
PORT = int(os.environ.get("SE_PORT", "18443"))
TLS = ssl.create_default_context(cafile=str(ROOT / "cert"))


def request(path, body=None):
    client = http.client.HTTPSConnection("127.0.0.1", PORT, context=TLS, timeout=4)
    try:
        headers = {
            "Authorization": "Bearer " + (ROOT / "operator").read_text().strip(),
            "Content-Type": "application/json",
            "X-Refresh-Mode": "local",
        }
        client.request(
            "POST" if body else "GET",
            path,
            body=json.dumps(body) if body else None,
            headers=headers,
        )
        response = client.getresponse()
        if response.status not in (200, 202):
            raise SystemExit("unexpected response status " + str(response.status))
        return json.load(response)
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["ready", "enqueue", "check"])
    parser.add_argument("id", type=UUID, nargs="?")
    args = parser.parse_args()
    if request("/health") != {"status": "ok"} or request("/ready") != {"status": "ready"}:
        raise SystemExit("service unavailable")
    if args.mode == "ready":
        print("healthy and ready over TLS")
    elif args.mode == "enqueue":
        result = request(
            "/v1/search-runs", {"market": "RU", "title_keywords": ["Synthetic Engineer"]}
        )
        if result["status"] != "QUEUED":
            raise SystemExit("expected queued run")
        print(UUID(result["search_run_id"]))
    else:
        if not args.id:
            parser.error("expected a run id")
        for _ in range(100):
            state = request("/v1/search-runs/" + str(args.id))["status"]
            if state == "BLOCKED":
                print("worker completed with all real routes blocked")
                return
            if state == "FAILED":
                break
            time.sleep(0.2)
        raise SystemExit("unexpected run state " + state)


if __name__ == "__main__":
    main()

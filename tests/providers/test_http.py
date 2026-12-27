"""Exercise actual response framing on a private loopback server, without external DNS."""

import json
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest

from search_engine.policy import Policy
from search_engine.ports import Route
from search_engine.transport.http import Cursors, Failover, Fault, Http

NOW = datetime(2026, 12, 26, tzinfo=UTC)
MAIL = Route(provider_id="P03", channel="EMAIL", policy_revision="fixture")
API = Route(provider_id="P12", channel="REST", policy_revision="fixture")
URL = "https://himalayas.app/jobs/api/search"
INBOX = "https://gmail.googleapis.com/gmail/v1/users/me/history"


@pytest.fixture
def server():
    pending, received = [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            received.append(self.path)
            status, fields, data = pending.pop(0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for name, value in fields.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as listener, httpx.HTTPTransport() as wire:
        thread = Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def local(request):
            # The only injected transport; do not forward headers or credentials.
            url = f"http://127.0.0.1:{listener.server_port}" + request.url.path
            return wire.handle_request(
                httpx.Request("GET", url, extensions={"timeout": {"read": 1}})
            )

        try:
            yield pending, received, httpx.MockTransport(local)
        finally:
            listener.shutdown()
            thread.join(1)


def client(server, route=API, *, policy=None, reserve=lambda _: True, **kwargs):
    return Http(
        "owner",
        route,
        policy or Policy.synthetic("owner", [route], NOW),
        lambda: NOW,
        reserve,
        transport=server[2],
        **kwargs,
    )


def test_retries_charge_every_attempt_and_check_policy(server):
    pending, received, _ = server
    charges, waits = [], []
    pending.extend([(429, {"Retry-After": "2"}, {}), (502, {}, {}), (200, {}, {"ok": True})])
    with client(server, sleep=waits.append, reserve=lambda n: charges.append(n) is None) as http:
        assert http.get(URL, units=5).json() == {"ok": True}
        assert len(set(http.attempts)) == 3
    assert waits == [2, 1] and charges == [5] * 3 and len(received) == 3
    policy = Policy.synthetic("owner", [API], NOW)
    pending.append((503, {}, {}))
    with client(
        server, policy=policy, sleep=lambda _: policy.revoke("owner", API, "fetch")
    ) as http:
        for _ in range(2):
            with pytest.raises(Fault, match="POLICY_BLOCKED"):
                http.get(URL)
    assert len(received) == 4


def test_gmail_rate_limit_only_for_positive_quota_code(server):
    pending, received, _ = server

    def error(reason):
        return (403, {}, {"error": {"errors": [{"reason": reason}]}})

    pending.extend([error("userRateLimitExceeded"), (200, {}, {}), error("forbidden")])
    waits = []
    with client(server, MAIL, sleep=waits.append) as http:
        assert http.get(INBOX).status == 200
        with pytest.raises(Fault, match="ACCESS_DENIED"):
            http.get(INBOX)
    assert waits == [0.5] and len(received) == 3


def test_broken_frame_retried_but_overflow_and_cursor_loop_stop(server):
    pending, received, _ = server
    pending.extend(
        [(200, {"Content-Length": "20"}, {}), (200, {}, {}), (200, {}, {"value": "x" * 21})]
    )
    with client(server, max_bytes=20, sleep=lambda _: None) as http:
        assert http.get(URL).json() == {}
        with pytest.raises(Fault, match="BODY_LIMIT"):
            http.get(URL)
    assert len(received) == 3
    pending.extend([(200, {}, {"nextCursor": "A"})] * 2)
    cursor = Cursors()
    with client(server) as http:
        assert cursor.advance(http.get(URL).json()["nextCursor"]) == "A"
        with pytest.raises(Fault, match="CURSOR_CYCLE"):
            cursor.advance(http.get(URL).json()["nextCursor"])
    assert len(received) == 5


def test_failover_preserves_shared_quota_and_records_controlled_recovery(server):
    pending, received, _ = server
    pending.extend(
        [
            (429, {"Retry-After": "60"}, {}),
            (503, {}, {}),
            (200, {}, {}),
            (200, {}, {}),
            (200, {}, {}),
        ]
    )
    fallback = Failover(lambda: True)
    with client(server, retries=0) as http:

        def primary():
            return http.get(URL)

        def browse():
            return http.get("https://himalayas.app/jobs/api")

        with pytest.raises(Fault, match="RATE_LIMITED"):
            fallback.run(primary, browse)
        assert len(received) == 1 and not fallback.on_reserve
        fallback.run(primary, browse)
        fallback.run(primary, browse)
        fallback.run(primary, browse, reconciled=True)
    assert fallback.events == ["FALLBACK:UNAVAILABLE", "PRIMARY_RECOVERED"]
    assert received[-3:] == ["/jobs/api", "/jobs/api", "/jobs/api/search"]
    assert not fallback.on_reserve


def test_rejected_reserve_is_never_called(server):
    pending, received, _ = server
    pending.append((503, {}, {}))
    with client(server, retries=0) as http, pytest.raises(Fault, match="UNAVAILABLE"):
        Failover(lambda: False).run(
            lambda: http.get(URL), lambda: pytest.fail("unexpected reserve")
        )
    assert len(received) == 1

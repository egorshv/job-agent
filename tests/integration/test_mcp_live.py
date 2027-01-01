"""Exercise the stdio client and a scripted, loopback-only stand with synthetic grants."""

import asyncio
import json
import sys
from collections import deque
from contextlib import nullcontext
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters, stdio_client

from search_engine import stand as local_stand
from search_engine.mcp import __main__ as cli

pytestmark = pytest.mark.anyio
RUN_ID = "860b03f6-222b-4c55-971d-ebcc8ff4c635"
RUNS = "/api/live/runs"
UNTIL = "2090-01-01T00:00:00Z"
GRANT = {"basis": "local test", "approved_until": UNTIL}
ACCESS = {"recipient": "hermes-local", "sources": {"P12": GRANT, "P03": GRANT}}
QUERY = {"market": "ALL", "title_keywords": ["Python"], "exclude_keywords": ["Junior"]}
LIVE = {**QUERY, "mode": "live", "sources": ["P12"]}
JOB = {
    "title": "Python Engineer",
    "company": "Test Company",
    "markets": ["INTERNATIONAL"],
    "sources": ["P12"],
    "status": "OPEN",
    "url": "https://himalayas.app/companies/test/jobs/python?utm_source=api",
    "attribution": "https://himalayas.app",
    "valid_until": "2091-01-01T00:00:00Z",
}
LISTED = JOB | {
    "markets": ["RU"],
    "sources": ["P03"],
    "status": "LISTED",
    "company": None,
    "url": "https://hh.ru/vacancy/123",
    "attribution": "https://hh.ru",
    "valid_until": "2089-01-01T00:00:00Z",
}
RESULT = {"id": RUN_ID, "mode": "live", "source": "P12", "status": "COMPLETED", "items": [JOB]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.calls.append((self.command, self.path, json.loads(body) if body else None))
        if (
            self.headers.get_all("X-Search-Stand") != [self.server.expected_header]
            or not self.server.replies
        ):
            self.send_error(403)
            return
        status, payload = self.server.replies.popleft()
        if status is None:  # Disconnect before sending any HTTP response.
            return
        if callable(payload):
            payload = payload()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if status == 307:
            self.send_header("Location", "/must-not-follow")
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    do_POST = do_GET


def queued(*sources):
    query = "&".join(f"source={source}" for source in sources)
    path = f"live/runs/{RUN_ID}?{query}"
    return 202, {"id": RUN_ID, "path": path, "status": "QUEUED"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def stand(tmp_path):
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.expected_header = "1"
        server.calls = []
        server.replies = deque()
        server.access = tmp_path / "delivery.json"
        server.access.write_text(json.dumps(ACCESS))
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
async def client(stand, capfd):
    server = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "search_engine.mcp",
            "--live-access",
            str(stand.access),
            "--stand-port",
            str(stand.server_port),
        ],
    )
    async with (
        asyncio.timeout(30),
        stdio_client(server, errlog=sys.stderr) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session
    assert "PRIVATE_MARKER" not in capfd.readouterr().err


async def call(client, args, error=None):
    reply = await client.call_tool("search_jobs", args)
    (block,) = reply.content
    if error:
        assert reply.isError and reply.structuredContent is None
        assert block.text == error
        return
    assert not reply.isError and reply.structuredContent == json.loads(block.text)
    return reply.structuredContent


async def test_live_requires_explicit_sources_and_valid_query(client, stand):
    (tool,) = (await client.list_tools()).tools
    assert tool.name == "search_jobs"
    assert {"mode", "sources"} <= tool.inputSchema["properties"].keys()
    demo = await call(client, QUERY)
    assert demo["mode"] == "demo" and demo["count"] > 0
    assert await call(client, QUERY | {"mode": "demo"}) == demo
    for args in [
        QUERY | {"mode": "live"},
        LIVE | {"mode": "demo"},
        LIVE | {"sources": []},
        LIVE | {"sources": ["P12", "P12"]},
        LIVE | {"title_keywords": ["Python"] * 11},
        LIVE | {"private_read": True},
        LIVE | {"recipient": "other"},
    ]:
        await call(client, args, "INVALID_STRUCTURE")
    await call(client, LIVE | {"title_keywords": ["!!!"]}, "INVALID_TERM")
    await call(client, LIVE | {"exclude_keywords": ["Python"]}, "UNSATISFIABLE")
    assert stand.calls == []


async def test_live_projects_only_permitted_fields_and_polls_the_same_run(client, stand):
    sources = ["P12", "P03"]
    wait = {"mode": "live", "id": RUN_ID, "sources": sources, "status": "WAITING"}
    result = wait | {
        "status": "PARTIAL",
        "items": [JOB | {"titles": ["HIDDEN"], "job_id": "HIDDEN"}, LISTED],
        "unknown_market_items": [JOB],
        "warnings": ["HIDDEN"],
        "stats": {"snapshot": 99},
    }
    stand.replies.extend([queued(*sources), (200, wait), (200, result)])
    args = QUERY | {"sources": sources, "published_within_hours": 24}
    data = await call(client, args | {"mode": "live"})
    poll = ("GET", f"{RUNS}/{RUN_ID}?source=P12&source=P03", None)
    post = ("POST", RUNS, args | {"public_read": True, "private_read": True})
    assert stand.calls == [post, poll, poll]
    first, second = data["items"]
    assert data == {"mode": "live", "status": "PARTIAL", "count": 2, "items": [first, second]}
    assert first == JOB | {"valid_until": first["valid_until"]}
    assert second == LISTED | {"valid_until": second["valid_until"]}
    assert datetime.fromisoformat(first["valid_until"]) == datetime.fromisoformat(UNTIL)
    assert datetime.fromisoformat(second["valid_until"]) == datetime.fromisoformat(
        LISTED["valid_until"]
    )


async def test_live_rechecks_delivery_access_before_submit_and_before_reply(client, stand):
    expired = GRANT | {"approved_until": "2000-01-01T00:00:00Z"}
    for access in [
        ACCESS | {"recipient": "remote"},
        ACCESS | {"sources": {"P12": GRANT}},
        ACCESS | {"sources": {"P12": GRANT, "P03": expired}},
    ]:
        stand.access.write_text(json.dumps(access))
        await call(client, LIVE | {"sources": ["P12", "P03"]}, "LIVE_DENIED")
    stand.access.write_text(json.dumps(ACCESS | {"sources": {"P13": GRANT}}))
    await call(client, LIVE | {"sources": ["P13"]}, "LIVE_DENIED")
    assert stand.calls == []

    def revoke():
        stand.access.unlink()
        return RESULT

    stand.access.write_text(json.dumps(ACCESS))
    stand.replies.extend([queued("P12"), (200, revoke)])
    await call(client, LIVE, "LIVE_DENIED")
    assert len(stand.calls) == 2
    await call(client, LIVE, "LIVE_DENIED")
    assert len(stand.calls) == 2


async def test_live_never_falls_back_or_exposes_failed_responses(client, stand):
    for status, expected in [
        (None, "LIVE_UNAVAILABLE"),
        (307, "LIVE_UNAVAILABLE"),
        (503, "LIVE_UNAVAILABLE"),
        (409, "LIVE_DENIED"),
    ]:
        before = len(stand.calls)
        stand.replies.append((status, {"code": "PRIVATE_MARKER"}))
        await call(client, LIVE, expected)
        assert len(stand.calls) == before + 1

    for patch, expected in [
        ({"status": "BLOCKED"}, "LIVE_DENIED"),
        ({"status": "FAILED"}, "LIVE_FAILED"),
        ({"mode": "demo"}, "LIVE_UNAVAILABLE"),
        ({"source": "P03"}, "LIVE_UNAVAILABLE"),
        ({"items": [LISTED]}, "LIVE_UNAVAILABLE"),
        ({"id": "5af822d3-0e53-4808-9711-b49ece382293"}, "LIVE_UNAVAILABLE"),
        ({"items": [JOB | {"url": "https://hh.ru/vacancy/123"}]}, "LIVE_UNAVAILABLE"),
        ({"items": [JOB | {"status": "LISTED"}]}, "LIVE_UNAVAILABLE"),
        ({"items": [JOB | {"valid_until": "2000-01-01T00:00:00Z"}]}, "LIVE_UNAVAILABLE"),
    ]:
        result = RESULT | {"warnings": ["PRIVATE_MARKER"]} | patch
        stand.replies.extend([queued("P12"), (200, result)])
        await call(client, LIVE, expected)
    stand.replies.extend([queued("P12"), (200, RESULT | {"items": []})])
    assert await call(client, LIVE) == {
        "mode": "live",
        "status": "COMPLETED",
        "count": 0,
        "items": [],
    }


@pytest.mark.parametrize("channel", ["HTML", "EMAIL"])
async def test_mcp_pins_p13_channel_on_submission_and_poll(client, stand, channel):
    grants = {"P12": GRANT, "P13": GRANT | {"channel": channel}}
    stand.access.write_text(json.dumps(ACCESS | {"sources": grants}))
    stand.expected_header = f"mcp-p13-{channel}"
    sources = ["P12", "P13"]
    result = {"mode": "live", "id": RUN_ID, "sources": sources, "status": "COMPLETED", "items": []}
    stand.replies.extend([queued(*sources), (200, result)])
    data = await call(client, LIVE | {"sources": sources})
    assert data == {"mode": "live", "status": "COMPLETED", "count": 0, "items": []}
    assert [(method, path) for method, path, _ in stand.calls] == [
        ("POST", RUNS),
        ("GET", f"{RUNS}/{RUN_ID}?source=P12&source=P13"),
    ]


@pytest.mark.parametrize(("active", "other"), [("HTML", "EMAIL"), ("EMAIL", "HTML")])
def test_stand_checks_channel_before_first_enqueue_and_before_read(monkeypatch, active, other):
    public, private = Mock(), Mock()
    private.ingestion.permits.route.channel = active
    public.get.return_value.finished_at = private.get.return_value.finished_at = None
    services = {"live": public, "live_p13": private}
    monkeypatch.setattr(local_stand, "readiness", lambda services, pid: None)
    app = local_stand.create_app(lambda: nullcontext((services, [])))
    body = QUERY | {"sources": ["P12", "P13"], "public_read": True, "private_read": True}
    with TestClient(app, base_url="http://localhost") as http:
        wrong = {"X-Search-Stand": f"mcp-p13-{other}"}
        assert http.post(RUNS, json=body, headers=wrong).status_code == 403
        public.submit_normalized.assert_not_called()
        private.submit_normalized.assert_not_called()
        for previous, header in enumerate((f"mcp-p13-{active}", "1")):
            headers = {"X-Search-Stand": header}
            response = http.post(RUNS, json=body, headers=headers)
            assert response.status_code == 202
            path = "/api/" + response.json()["path"]
            assert http.get(path, headers=wrong).status_code == 403
            assert public.get.call_count == private.get.call_count == previous
            assert http.get(path, headers=headers).status_code == 200


def test_http_rejects_live_access_before_startup(monkeypatch, tmp_path, capsys):
    access = tmp_path / "delivery.json"
    access.write_text(json.dumps(ACCESS))
    launch = Mock()
    monkeypatch.setattr(cli.uvicorn, "run", launch)
    monkeypatch.setenv("SEARCH_MCP_TOKEN", "x" * 32)
    monkeypatch.delenv("SEARCH_MCP_PUBLIC_HOST", raising=False)
    monkeypatch.setattr(sys, "argv", ["mcp", "--transport", "http", "--live-access", str(access)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "unrecognized arguments" not in capsys.readouterr().err
    launch.assert_not_called()

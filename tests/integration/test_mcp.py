"""Exercise the same Demo contract with both official MCP client transports."""

import asyncio
import json
import sys
from secrets import token_urlsafe

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.client.stdio import get_default_environment
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient

from search_engine.mcp.http import create_http_app

QUERY = {
    "market": "RU",
    "title_keywords": ["Python Developer", "Python-разработчик"],
    "exclude_keywords": ["Junior"],
}
MALFORMED = {"name": "search_jobs", "arguments": "FAKE_MARKER"}


async def search(client, **arguments):
    result = await client.call_tool("search_jobs", arguments)
    assert not result.isError
    (block,) = result.content
    data = result.structuredContent
    assert block.type == "text" and json.loads(block.text) == data
    assert set(data) == {"mode", "count", "items"}
    assert data["mode"] == "demo" and data["count"] == len(data["items"])
    return data["items"]


async def check_search(client):
    await client.initialize()
    (tool,) = (await client.list_tools()).tools
    assert tool.name == "search_jobs" and tool.annotations.readOnlyHint
    assert set(tool.inputSchema["required"]) == {"market", "title_keywords"}
    assert tool.inputSchema["additionalProperties"] is False
    assert set(tool.outputSchema["properties"]) == {"mode", "count", "items"}

    # J1 has two copies aged 6 and 30 hours. Junior J2 must stay excluded.
    (job,) = await search(client, **QUERY)
    assert set(job) == {"title", "markets", "sources"}
    assert job["title"] in ("Senior Python‑разработчик", "Python Developer")
    assert job["markets"] == ["RU"] and sorted(job["sources"]) == ["P03", "P14"]
    assert await search(client, **QUERY, published_within_hours=24) == [
        {"title": "Senior Python‑разработчик", "markets": ["RU"], "sources": ["P03"]}
    ]
    assert await search(client, market="RU", title_keywords=["LLM Engineer"]) == []
    assert await search(client, market="INTERNATIONAL", title_keywords=["LLM Engineer"]) == [
        {"title": "LLM Engineer", "markets": ["INTERNATIONAL"], "sources": ["P02"]}
    ]
    unknown_market = {"title_keywords": ["технический лидер"], "exclude_keywords": ["QA"]}
    assert await search(client, market="RU", **unknown_market) == []
    assert await search(client, market="ALL", **unknown_market) == [
        {"title": "Технический лидер", "markets": [], "sources": ["P14"]}
    ]

    for extra, code in [
        ({"mode": "live"}, "INVALID_STRUCTURE"),
        ({"sources": ["P12"]}, "INVALID_STRUCTURE"),
        ({"token": "do-not-echo"}, "INVALID_STRUCTURE"),
        ({"title_keywords": ["x" * 101]}, "INVALID_STRUCTURE"),
        ({"title_keywords": ["Python"] * 13}, "INVALID_STRUCTURE"),
        ({"published_within_hours": 7}, "INVALID_STRUCTURE"),
        ({"title_keywords": ["!!!"]}, "INVALID_TERM"),
        ({"exclude_keywords": ["Python"]}, "UNSATISFIABLE"),
    ]:
        rejected = await client.call_tool("search_jobs", QUERY | extra)
        assert rejected.isError and rejected.structuredContent is None
        assert [block.text for block in rejected.content] == [code]
    unknown = await client.call_tool("do_not_echo", QUERY)
    assert unknown.isError and [block.text for block in unknown.content] == ["UNKNOWN_TOOL"]


def test_stdio(capfd):
    async def run():
        server = StdioServerParameters(command=sys.executable, args=["-m", "search_engine.mcp"])
        async with (
            asyncio.timeout(30),
            stdio_client(server, errlog=sys.stderr) as (read, write),
            ClientSession(read, write) as client,
        ):
            await check_search(client)

    asyncio.run(run())
    stderr = capfd.readouterr().err
    assert "do-not-echo" not in stderr
    assert "do_not_echo" not in stderr


def test_stdio_malformed_arguments_do_not_leak():
    # Bypass ClientSession's local argument validation to exercise the server's SDK.
    def message(method, **fields):
        return (json.dumps({"jsonrpc": "2.0", "method": method, **fields}) + "\n").encode()

    async def run():
        pipe = asyncio.subprocess.PIPE
        server = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "search_engine.mcp",
            stdin=pipe,
            stdout=pipe,
            stderr=pipe,
            env=get_default_environment(),
        )
        try:
            async with asyncio.timeout(30):
                init = {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "qa", "version": "1"},
                }
                server.stdin.write(message("initialize", id=1, params=init))
                ready = await server.stdout.readline()
                assert "result" in json.loads(ready)
                stdout, stderr = await server.communicate(
                    message("notifications/initialized")
                    + message("tools/call", id=2, params=MALFORMED)
                )
                assert server.returncode == 0
                response = json.loads(stdout)
                assert response["id"] == 2 and response["error"]["code"] == -32602
                assert b"FAKE_MARKER" not in stdout
                assert b"FAKE_MARKER" not in stderr
        finally:
            if server.returncode is None:
                server.kill()
                await server.wait()

    asyncio.run(run())


def test_streamable_http_via_https_proxy():
    async def run():
        token = token_urlsafe()
        app = create_http_app(token=token, public_host="mcp.example.org")
        origin = "https://mcp.example.org"
        headers = {"Authorization": f"Bearer {token}", "Origin": origin}
        async with (
            asyncio.timeout(30),
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), headers=headers) as http,
            streamable_http_client(origin + "/mcp", http_client=http) as (read, write, _),
            ClientSession(read, write) as client,
        ):
            await check_search(client)

    asyncio.run(run())


def test_http_access_and_body_limits(caplog):
    token = token_urlsafe()
    auth = {"Authorization": f"Bearer {token}"}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with TestClient(create_http_app(token=token), base_url="http://127.0.0.1:8766") as client:
        client.headers["Accept"] = "application/json, text/event-stream"
        for headers in [{}, {"Authorization": f"Bearer {token_urlsafe()}"}, list(auth.items()) * 2]:
            assert client.post("/mcp", headers=headers, json=request).status_code == 401
        client.headers.update(auth)
        for header, code in [
            ({"Host": "other.example"}, 421),
            ({"Origin": "https://other.example"}, 403),
        ]:
            assert client.post("/mcp", headers=header, json=request).status_code == code
        large = client.post("/mcp", json=request | {"params": {"cursor": "x" * 65536}})
        assert large.status_code == 413
        assert client.post("/mcp", json=request).status_code == 200
        caplog.clear()
        bad = client.post("/mcp", json=request | {"method": "tools/call", "params": MALFORMED})
        assert bad.json()["error"]["code"] == -32602
        assert "FAKE_MARKER" not in bad.text
        assert "FAKE_MARKER" not in caplog.text


@pytest.mark.parametrize("token", ["", "x" * 31])
def test_http_rejects_missing_or_short_token(token):
    with pytest.raises(ValueError):
        create_http_app(token=token)

"""Authenticated, stateless Streamable HTTP behind a local TLS terminator."""

import re
from contextlib import asynccontextmanager
from hmac import compare_digest

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from .server import create_server

DEFAULT_PORT = 8766


class _Endpoint:
    def __init__(self, manager: StreamableHTTPSessionManager, token: str, origins: dict[str, str]):
        self.manager = manager
        self.token = token.encode("ascii")
        self.origins = origins

    def _authorize(self, headers: Headers) -> Response | None:
        values = headers.getlist("authorization")
        scheme, _, credential = values[0].partition(" ") if len(values) == 1 else ("", "", "")
        if scheme.lower() != "bearer" or not compare_digest(
            credential.encode("latin-1"), self.token
        ):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})

        # Match the exact pair, including the port. Reject duplicate headers before
        # forwarding to the SDK, without logging any untrusted header values.
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0] not in self.origins:
            return Response(status_code=421)
        origins = headers.getlist("origin")
        if origins and origins != [self.origins[hosts[0]]]:
            return Response(status_code=403)
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        error = self._authorize(Headers(scope=scope))
        if error is not None:
            await error(scope, receive, send)
        elif scope["method"] != "POST":
            # No unsolicited server messages or persistent sessions in this profile.
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
        else:
            await self.manager.handle_request(scope, receive, send)


def create_http_app(*, token: str, port: int = DEFAULT_PORT, public_host: str | None = None):
    if not token or not re.fullmatch(r"[a-zA-Z0-9._~+/-]{32,}=*", token):
        raise ValueError(
            "SEARCH_MCP_TOKEN must be a dedicated Bearer token of at least 32 characters"
        )
    if not 1 <= port <= 65535:
        raise ValueError("Invalid MCP port")
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    origins = {host: f"http://{host}" for host in hosts}
    if public_host is not None:
        if len(public_host) > 253 or not all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in public_host.split(".")
        ):
            raise ValueError("SEARCH_MCP_PUBLIC_HOST must be an exact DNS hostname")
        origins[public_host.lower()] = f"https://{public_host.lower()}"

    manager = StreamableHTTPSessionManager(
        app=create_server(), stateless=True, json_response=True, max_request_body_size=65536
    )

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    app = Starlette(routes=[Route("/mcp", _Endpoint(manager, token, origins))], lifespan=lifespan)
    app.router.redirect_slashes = False
    return app

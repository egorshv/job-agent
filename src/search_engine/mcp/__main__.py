"""Run with python -m search_engine.mcp [--transport http]."""

import argparse
import asyncio
import os
from pathlib import Path

import uvicorn
from mcp.server.stdio import stdio_server

from .http import DEFAULT_PORT, create_http_app
from .server import create_server


async def run_stdio(live_access: Path | None, stand_port: int):
    server = create_server(live_access=live_access, stand_port=stand_port)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    parser = argparse.ArgumentParser(description="Job Search Engine MCP (Demo by default)")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local HTTP port")
    parser.add_argument(
        "--live-access", type=Path, help="Local delivery permissions JSON (stdio only)"
    )
    parser.add_argument(
        "--stand-port", type=int, help="Live stand port on 127.0.0.1 (default 8765)"
    )
    args = parser.parse_args()
    if args.live_access is not None and args.transport != "stdio":
        parser.error("--live-access requires stdio")
    if args.stand_port is not None and (
        args.live_access is None or not 1 <= args.stand_port <= 65535
    ):
        parser.error("--stand-port requires --live-access and a port in 1..65535")
    if args.transport == "stdio":
        asyncio.run(run_stdio(args.live_access, args.stand_port or 8765))
        return

    try:
        app = create_http_app(
            token=os.environ.get("SEARCH_MCP_TOKEN", ""),
            port=args.port,
            public_host=os.environ.get("SEARCH_MCP_PUBLIC_HOST"),
        )
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn.run(
        app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False, ws="none"
    )


if __name__ == "__main__":
    main()

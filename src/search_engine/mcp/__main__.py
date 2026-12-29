"""Run with python -m search_engine.mcp [--transport http]."""

import argparse
import asyncio
import logging
import os

import uvicorn
from mcp.server.stdio import stdio_server

from .http import DEFAULT_PORT, create_http_app
from .server import create_server


async def run_stdio():
    server = create_server()
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def main():
    # SDK warnings and parse errors can include client-supplied names and values.
    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description="Job Search Engine MCP (synthetic demo only)")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local HTTP port")
    args = parser.parse_args()
    if args.transport == "stdio":
        asyncio.run(run_stdio())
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

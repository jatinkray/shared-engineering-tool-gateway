"""Run the gateway as an MCP server over stdio, for IDEs and coding agents.

Logs go to stderr so they never corrupt the JSON-RPC stream on stdout. Launch with:

    shared-tool-gateway-mcp            (console script)
    python -m shared_tool_gateway.mcp_stdio
"""

from __future__ import annotations

import anyio
from mcp.server.stdio import stdio_server

from .audit import JsonlAuditSink
from .config import Settings
from .logging_config import bind_transport, configure_logging
from .mcp_server import build_mcp_server
from .service import GatewayService
from .telemetry import configure_telemetry, shutdown_telemetry
from .tools import build_default_registry


async def _serve() -> None:
    settings = Settings.from_env()
    configure_logging(settings.log_level, stream="stderr")
    # Bound before server.run, so every task the server starts inherits it.
    bind_transport("mcp-stdio")
    configure_telemetry()
    registry = build_default_registry(settings=settings)
    service = GatewayService(registry, JsonlAuditSink(settings.audit_log_path))
    server = build_mcp_server(service, registry)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        shutdown_telemetry()


def main() -> None:
    anyio.run(_serve)


if __name__ == "__main__":
    main()

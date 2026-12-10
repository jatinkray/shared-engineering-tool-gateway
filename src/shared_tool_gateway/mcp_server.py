"""MCP (Model Context Protocol) adapter over the shared gateway service.

Agents and IDEs connect over MCP instead of REST. Each registered gateway tool is published
with its own Pydantic-generated JSON Schema as ``inputSchema``. Calls run through
``GatewayService.invoke``, the same core the REST API uses, so validation, errors, and audit
records match across both protocols. The gateway's Pydantic input model stays the only
validator; the MCP layer does not re-validate.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server

from .registry import ToolRegistry
from .service import GatewayService, InvocationOutcome


def _error_payload(outcome: InvocationOutcome) -> str:
    error: dict[str, Any] = {"code": outcome.code, "message": outcome.message}
    if outcome.details:
        error["details"] = outcome.details
    return json.dumps(
        {"ok": False, "invocation_id": outcome.invocation_id, "error": error},
        separators=(",", ":"),
    )


def build_mcp_server(service: GatewayService, registry: ToolRegistry) -> Server:
    """Create a low-level MCP server that publishes every registered gateway tool."""
    server = Server(
        "shared-engineering-tool-gateway",
        instructions=(
            "Read-only engineering lookups: work items, repository metadata, "
            "and documentation search. "
            "Call each tool with arguments that match its inputSchema."
        ),
    )

    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=tool.name,
                description=tool.description,
                inputSchema=tool.input_model.model_json_schema(),
                annotations=types.ToolAnnotations(readOnlyHint=tool.read_only),
            )
            for tool in registry.list_tools()
        ]

    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        outcome = await service.invoke(name, arguments or {})
        if not outcome.ok:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_error_payload(outcome))],
                isError=True,
            )
        payload = {"ok": True, "invocation_id": outcome.invocation_id, "data": outcome.data}
        return types.CallToolResult(
            content=[
                types.TextContent(type="text", text=json.dumps(payload, separators=(",", ":")))
            ],
            structuredContent=payload,
            isError=False,
        )

    _register_list_tools(server, list_tools)
    _register_call_tool(server, call_tool)
    return server


# The SDK's registration decorators are untyped, so these helpers are the one place that calls them.
# The handlers above stay fully typed.
ListToolsHandler = Callable[[], Awaitable[list[types.Tool]]]
CallToolHandler = Callable[[str, dict[str, Any]], Awaitable[types.CallToolResult]]


def _register_list_tools(server: Server, handler: ListToolsHandler) -> None:
    server.list_tools()(handler)  # type: ignore[no-untyped-call]


def _register_call_tool(server: Server, handler: CallToolHandler) -> None:
    server.call_tool(validate_input=False)(handler)

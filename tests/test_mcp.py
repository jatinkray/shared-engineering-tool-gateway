"""MCP adapter: tools are discoverable and invocable over MCP, with the same contract as REST."""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from conftest import read_audit
from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import BaseModel

from shared_tool_gateway.app import create_app
from shared_tool_gateway.audit import JsonlAuditSink
from shared_tool_gateway.config import Settings
from shared_tool_gateway.mcp_server import build_mcp_server
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry
from shared_tool_gateway.service import GatewayService
from shared_tool_gateway.tools import build_default_registry

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _mcp_server(audit_path: Path, registry: ToolRegistry | None = None):
    registry = registry or build_default_registry()
    service = GatewayService(registry, JsonlAuditSink(str(audit_path)))
    return build_mcp_server(service, registry)


def _run(server, action):
    async def main():
        async with create_connected_server_and_client_session(server) as client:
            return await action(client)

    return anyio.run(main)


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


# MCP-01: every registered tool is published with its Pydantic input schema.
def test_mcp_01_tools_listed_with_input_schema(tmp_path: Path) -> None:
    async def action(client):
        return (await client.list_tools()).tools

    tools = {t.name: t for t in _run(_mcp_server(tmp_path / "a.jsonl"), action)}
    assert set(tools) == {"get_work_item", "get_repository_info", "search_documentation"}
    assert "work_item_id" in tools["get_work_item"].inputSchema["properties"]
    assert tools["get_work_item"].annotations.readOnlyHint is True


# MCP-02: a valid call returns the tool data with isError false and one audit line.
def test_mcp_02_valid_call_succeeds_and_is_audited(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        return await client.call_tool("get_work_item", {"work_item_id": "WI-1001"})

    result = _run(_mcp_server(audit), action)
    assert result.isError is False
    body = _payload(result)
    assert body["data"]["title"] == "Add deployment health checks"
    assert read_audit(audit)[-1]["outcome"] == "success"


# MCP-03: error codes match REST, and the MCP call is flagged as an error.
@pytest.mark.parametrize(
    "tool, arguments, code",
    [
        ("get_work_item", {"work_item_id": "bad"}, "INPUT_VALIDATION_FAILED"),
        ("get_work_item", {"work_item_id": "WI-9999"}, "RESOURCE_NOT_FOUND"),
        ("no_such_tool", {}, "TOOL_NOT_FOUND"),
    ],
    ids=["validation", "not_found", "unknown_tool"],
)
def test_mcp_03_errors_match_gateway_codes(
    tmp_path: Path, tool: str, arguments: dict, code: str
) -> None:
    async def action(client):
        return await client.call_tool(tool, arguments)

    result = _run(_mcp_server(tmp_path / "a.jsonl"), action)
    assert result.isError is True
    body = _payload(result)
    assert body["ok"] is False
    assert body["error"]["code"] == code
    assert body["invocation_id"]


# MCP-04: MCP and REST return the same error code for the same input.
def test_mcp_04_mcp_and_rest_agree(tmp_path: Path) -> None:
    rest = TestClient(create_app(settings=Settings(audit_log_path=str(tmp_path / "r.jsonl"))))
    rest_code = rest.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}}
    ).json()["error"]["code"]

    async def action(client):
        return await client.call_tool("get_work_item", {"work_item_id": "WI-9999"})

    mcp_code = _payload(_run(_mcp_server(tmp_path / "m.jsonl"), action))["error"]["code"]
    assert mcp_code == rest_code == "RESOURCE_NOT_FOUND"


# MCP-05: an MCP-side tool failure is normalized and does not leak the exception message.
def test_mcp_05_execution_failure_is_normalized(tmp_path: Path) -> None:
    class Boom(EngineeringTool):
        name = "boom"
        description = "Raises a secret-bearing error."
        input_model = type("Empty", (BaseModel,), {})

        def execute(self, data: BaseModel) -> dict:
            raise RuntimeError("password=SENTINEL-7f3")

    registry = ToolRegistry()
    registry.register(Boom())

    async def action(client):
        return await client.call_tool("boom", {})

    result = _run(_mcp_server(tmp_path / "a.jsonl", registry), action)
    text = result.content[0].text
    assert result.isError is True
    assert _payload(result)["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert "SENTINEL-7f3" not in text


# MCP-06: a tool added to the registry is exposed over MCP without touching the adapter.
def test_mcp_06_new_tool_appears_over_mcp(tmp_path: Path) -> None:
    class Echo(EngineeringTool):
        name = "echo"
        description = "Echo a value."
        input_model = type("EchoInput", (BaseModel,), {"__annotations__": {"value": str}})

        def execute(self, data: BaseModel) -> dict:
            return {"value": data.value}

    registry = ToolRegistry()
    registry.register(Echo())

    async def action(client):
        listed = [t.name for t in (await client.list_tools()).tools]
        called = await client.call_tool("echo", {"value": "hi"})
        return listed, called

    listed, called = _run(_mcp_server(tmp_path / "a.jsonl", registry), action)
    assert listed == ["echo"]
    assert _payload(called)["data"] == {"value": "hi"}


# MCP-07: the /mcp HTTP endpoint serves initialize, tools/list, and tools/call on the same app as REST.
def test_mcp_07_http_endpoint_serves_mcp_and_rest(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"
    app = create_app(settings=Settings(audit_log_path=str(audit)))
    with TestClient(app) as client:
        init = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
            headers=MCP_HEADERS,
        )
        assert init.status_code == 200
        listed = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            headers=MCP_HEADERS,
        ).json()["result"]["tools"]
        assert "get_work_item" in {t["name"] for t in listed}
        called = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_work_item", "arguments": {"work_item_id": "WI-1002"}},
            },
            headers=MCP_HEADERS,
        ).json()["result"]
        assert called["isError"] is False
        assert called["structuredContent"]["data"]["id"] == "WI-1002"
        assert client.get("/health").status_code == 200


# MCP-08: the stdio entrypoint serves the same tools to a subprocess client.
def test_mcp_08_stdio_entrypoint_round_trip(tmp_path: Path) -> None:
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "shared_tool_gateway.mcp_stdio"],
        env={"AUDIT_BACKEND": "jsonl", "AUDIT_LOG_PATH": str(tmp_path / "stdio.jsonl"), "PATH": ""},
    )

    async def main():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listed = [t.name for t in (await session.list_tools()).tools]
            result = await session.call_tool("get_work_item", {"work_item_id": "WI-1003"})
            return listed, result

    listed, result = anyio.run(main)
    assert "get_work_item" in listed
    assert result.isError is False
    assert read_audit(tmp_path / "stdio.jsonl")[-1]["outcome"] == "success"

"""MCP adapter QA scenarios: contract parity with REST, protocol edges, audit, concurrency, transports.

Complements tests/test_mcp.py (MCP-01..08). IDs here are MCPQ-nn.
"""

from __future__ import annotations

import json
import subprocess
import sys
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
from shared_tool_gateway.registry import EngineeringTool, ResourceNotFoundError, ToolRegistry
from shared_tool_gateway.service import GatewayService
from shared_tool_gateway.tools import build_default_registry

HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
SENTINEL = "SENTINEL-7f3"


class EmptyInput(BaseModel):
    pass


def _server(audit: Path, registry: ToolRegistry | None = None):
    registry = registry or build_default_registry()
    return build_mcp_server(GatewayService(registry, JsonlAuditSink(str(audit))), registry)


def _run(server, action):
    async def main():
        async with create_connected_server_and_client_session(server) as client:
            return await action(client)

    return anyio.run(main)


def _body(result) -> dict:
    return json.loads(result.content[0].text)


def _rest(tmp_path: Path) -> TestClient:
    return TestClient(create_app(settings=Settings(audit_log_path=str(tmp_path / "rest.jsonl"))))


def _rpc(client: TestClient, method: str, params: dict | None = None, id_: int = 1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=HEADERS)


# ---------------------------------------------------------------- listing and schema parity


# MCPQ-01: MCP and REST publish identical tool names, descriptions, and input schemas.
def test_mcpq_01_listing_matches_rest_discovery(tmp_path: Path) -> None:
    rest_tools = {t["name"]: t for t in _rest(tmp_path).get("/v1/tools").json()["tools"]}

    async def action(client):
        return (await client.list_tools()).tools

    mcp_tools = {t.name: t for t in _run(_server(tmp_path / "m.jsonl"), action)}
    assert set(mcp_tools) == set(rest_tools)
    for name, tool in mcp_tools.items():
        assert tool.description == rest_tools[name]["description"]
        assert tool.inputSchema == rest_tools[name]["input_schema"]


# MCPQ-02: every published schema is an object that forbids extra properties.
def test_mcpq_02_schemas_are_strict_objects(tmp_path: Path) -> None:
    async def action(client):
        return (await client.list_tools()).tools

    for tool in _run(_server(tmp_path / "a.jsonl"), action):
        assert tool.inputSchema["type"] == "object"
        assert tool.inputSchema.get("additionalProperties") is False
        assert all("description" in p for p in tool.inputSchema["properties"].values())


# MCPQ-03: every tool is annotated read-only and listing is stable across calls.
def test_mcpq_03_annotations_and_stable_order(tmp_path: Path) -> None:
    async def action(client):
        first = [t.name for t in (await client.list_tools()).tools]
        second = [t.name for t in (await client.list_tools()).tools]
        tools = (await client.list_tools()).tools
        return first, second, tools

    first, second, tools = _run(_server(tmp_path / "a.jsonl"), action)
    assert first == second == sorted(first)
    assert all(t.annotations.readOnlyHint is True for t in tools)


# ---------------------------------------------------------------- success parity for each tool

SUCCESS_CASES = [
    ("get_work_item", {"work_item_id": "WI-1002"}),
    ("get_repository_info", {"repository_id": "platform-infra"}),
    ("search_documentation", {"query": "health checks", "limit": 2}),
]


# MCPQ-04: each tool returns the same data over MCP as over REST.
@pytest.mark.parametrize("tool, arguments", SUCCESS_CASES, ids=[c[0] for c in SUCCESS_CASES])
def test_mcpq_04_success_data_matches_rest(tmp_path: Path, tool: str, arguments: dict) -> None:
    rest = _rest(tmp_path).post("/v1/invoke", json={"tool_name": tool, "input": arguments}).json()

    async def action(client):
        return await client.call_tool(tool, arguments)

    result = _run(_server(tmp_path / "m.jsonl"), action)
    assert result.isError is False
    assert _body(result)["data"] == rest["data"]


# MCPQ-05: structuredContent mirrors the JSON text on success.
def test_mcpq_05_structured_content_mirrors_text(tmp_path: Path) -> None:
    async def action(client):
        return await client.call_tool("get_work_item", {"work_item_id": "WI-1001"})

    result = _run(_server(tmp_path / "a.jsonl"), action)
    assert result.structuredContent == _body(result)
    assert result.structuredContent["ok"] is True
    assert len(result.content) == 1 and result.content[0].type == "text"


# ---------------------------------------------------------------- validation parity

VALIDATION_CASES = [
    ("get_work_item", {}, "missing required"),
    ("get_work_item", {"work_item_id": 1001}, "wrong type"),
    ("get_work_item", {"work_item_id": "wi-1001"}, "pattern"),
    ("get_work_item", {"work_item_id": "WI-1001", "extra": 1}, "extra key"),
    ("get_repository_info", {"repository_id": "A"}, "too short and uppercase"),
    ("get_repository_info", {"repository_id": "a" * 41}, "too long"),
    ("search_documentation", {"query": "x"}, "query too short"),
    ("search_documentation", {"query": "ab", "limit": 0}, "limit below min"),
    ("search_documentation", {"query": "ab", "limit": 11}, "limit above max"),
    ("search_documentation", {"query": "ab", "limit": "abc"}, "limit not a number"),
]


# MCPQ-06: invalid arguments give the same code and the same field details over both protocols.
@pytest.mark.parametrize(
    "tool, arguments, _why", VALIDATION_CASES, ids=[c[2] for c in VALIDATION_CASES]
)
def test_mcpq_06_validation_errors_match_rest(
    tmp_path: Path, tool: str, arguments: dict, _why: str
) -> None:
    rest = _rest(tmp_path).post("/v1/invoke", json={"tool_name": tool, "input": arguments})

    async def action(client):
        return await client.call_tool(tool, arguments)

    result = _run(_server(tmp_path / "m.jsonl"), action)
    assert result.isError is True
    error = _body(result)["error"]
    assert error["code"] == rest.json()["error"]["code"] == "INPUT_VALIDATION_FAILED"
    assert error["details"] == rest.json()["error"]["details"]


# MCPQ-07: a rejected value is never echoed back in the MCP error text.
def test_mcpq_07_invalid_value_not_echoed(tmp_path: Path) -> None:
    async def action(client):
        return await client.call_tool("get_work_item", {"work_item_id": f"WI-{SENTINEL}"})

    result = _run(_server(tmp_path / "a.jsonl"), action)
    assert result.isError is True
    assert SENTINEL not in result.content[0].text


# MCPQ-08: omitted arguments behave like an empty object (validation error, not a crash).
def test_mcpq_08_omitted_arguments_treated_as_empty(tmp_path: Path) -> None:
    async def action(client):
        return await client.call_tool("get_work_item", None)

    result = _run(_server(tmp_path / "a.jsonl"), action)
    assert result.isError is True
    assert _body(result)["error"]["code"] == "INPUT_VALIDATION_FAILED"


# MCPQ-09: boundary lengths (200 and 201 character queries) behave as the schema says.
def test_mcpq_09_query_length_boundaries(tmp_path: Path) -> None:
    async def action(client):
        ok = await client.call_tool("search_documentation", {"query": "a" * 200})
        bad = await client.call_tool("search_documentation", {"query": "a" * 201})
        return ok, bad

    ok, bad = _run(_server(tmp_path / "a.jsonl"), action)
    assert ok.isError is False
    assert bad.isError is True


# MCPQ-10: unicode input is accepted and does not break JSON text content.
def test_mcpq_10_unicode_arguments(tmp_path: Path) -> None:
    async def action(client):
        return await client.call_tool("search_documentation", {"query": "健康 🚀 café"})

    result = _run(_server(tmp_path / "a.jsonl"), action)
    assert result.isError is False
    assert _body(result)["data"]["query"] == "健康 🚀 café"


# ---------------------------------------------------------------- error handling


def _custom_registry(tool: EngineeringTool) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(tool)
    return registry


def _raising(name: str, error: BaseException) -> EngineeringTool:
    class Raising(EngineeringTool):
        description = "Raises a configured error."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            raise error

    Raising.name = name
    return Raising()


# MCPQ-11: only ResourceNotFoundError is a 404-class result; other exceptions are TOOL_EXECUTION_FAILED.
@pytest.mark.parametrize(
    "error, code",
    [
        (ResourceNotFoundError("gone"), "RESOURCE_NOT_FOUND"),
        (LookupError("x"), "TOOL_EXECUTION_FAILED"),
        (KeyError("k"), "TOOL_EXECUTION_FAILED"),
        (ValueError("v"), "TOOL_EXECUTION_FAILED"),
    ],
    ids=["not_found", "lookup", "key", "value"],
)
def test_mcpq_11_exception_mapping(tmp_path: Path, error: BaseException, code: str) -> None:
    async def action(client):
        return await client.call_tool("t", {})

    result = _run(_server(tmp_path / "a.jsonl", _custom_registry(_raising("t", error))), action)
    assert result.isError is True
    assert _body(result)["error"]["code"] == code


# MCPQ-12: exception text never reaches the client or the audit file.
def test_mcpq_12_exception_text_not_leaked(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        return await client.call_tool("t", {})

    result = _run(
        _server(audit, _custom_registry(_raising("t", RuntimeError(f"password={SENTINEL}")))),
        action,
    )
    assert SENTINEL not in result.content[0].text
    assert SENTINEL not in audit.read_text()


# MCPQ-13: an unwritable audit path fails closed over MCP, as it does over REST.
def test_mcpq_13_audit_failure_fails_closed(tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")

    async def action(client):
        return await client.call_tool("get_work_item", {"work_item_id": "WI-1001"})

    result = _run(_server(blocker / "a.jsonl"), action)
    assert result.isError is True
    assert _body(result)["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert "data" not in _body(result)


# ---------------------------------------------------------------- audit correlation


# MCPQ-14: the returned invocation_id equals the audit line, for success and for failure.
def test_mcpq_14_invocation_id_matches_audit(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        ok = await client.call_tool("get_work_item", {"work_item_id": "WI-1001"})
        bad = await client.call_tool("get_work_item", {"work_item_id": "WI-9999"})
        return ok, bad

    ok, bad = _run(_server(audit), action)
    lines = read_audit(audit)
    assert [line["invocation_id"] for line in lines] == [
        _body(ok)["invocation_id"],
        _body(bad)["invocation_id"],
    ]
    assert lines[0]["outcome"] == "success" and "error_code" not in lines[0]
    assert lines[1]["outcome"] == "failure" and lines[1]["error_code"] == "RESOURCE_NOT_FOUND"
    assert all(line["tool_name"] == "get_work_item" for line in lines)


# MCPQ-15: input values never reach the audit file.
def test_mcpq_15_audit_excludes_inputs(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        await client.call_tool("search_documentation", {"query": SENTINEL})

    _run(_server(audit), action)
    assert SENTINEL not in audit.read_text()


# MCPQ-16: an unknown tool is audited as TOOL_NOT_FOUND.
def test_mcpq_16_unknown_tool_is_audited(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        return await client.call_tool("no_such_tool", {})

    result = _run(_server(audit), action)
    assert _body(result)["error"]["code"] == "TOOL_NOT_FOUND"
    assert read_audit(audit)[-1]["error_code"] == "TOOL_NOT_FOUND"


# MCPQ-17: listing tools is not an invocation and writes no audit line.
def test_mcpq_17_listing_is_not_audited(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        await client.list_tools()

    _run(_server(audit), action)
    assert not audit.exists()


# ---------------------------------------------------------------- concurrency


# MCPQ-18: 25 concurrent calls all succeed, with unique invocation ids and one audit line each.
def test_mcpq_18_concurrent_calls(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"

    async def action(client):
        results = []

        async def one(i: int) -> None:
            results.append(
                await client.call_tool("get_work_item", {"work_item_id": f"WI-100{1 + i % 3}"})
            )

        async with anyio.create_task_group() as tg:
            for i in range(25):
                tg.start_soon(one, i)
        return results

    results = _run(_server(audit), action)
    ids = {_body(r)["invocation_id"] for r in results}
    assert len(results) == 25 and len(ids) == 25
    assert all(r.isError is False for r in results)
    assert len(read_audit(audit)) == 25


# MCPQ-19: a slow tool does not block a fast call (tools run off the event loop).
def test_mcpq_19_slow_tool_does_not_block_fast_tool(tmp_path: Path) -> None:
    import time

    class Slow(EngineeringTool):
        name = "slow"
        description = "Sleeps for a second."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            time.sleep(1.0)
            return {}

    class Fast(EngineeringTool):
        name = "fast"
        description = "Returns immediately."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            return {}

    registry = ToolRegistry()
    registry.register(Slow())
    registry.register(Fast())

    async def action(client):
        durations = {}

        async def timed(name: str) -> None:
            started = time.perf_counter()
            await client.call_tool(name, {})
            durations[name] = time.perf_counter() - started

        async with anyio.create_task_group() as tg:
            tg.start_soon(timed, "slow")
            await anyio.sleep(0.1)
            tg.start_soon(timed, "fast")
        return durations

    durations = _run(_server(tmp_path / "a.jsonl", registry), action)
    assert durations["fast"] < 0.5 < durations["slow"]


# ---------------------------------------------------------------- dynamic registry


# MCPQ-20: a tool registered after the server is built is listed and callable.
def test_mcpq_20_late_registration_is_visible(tmp_path: Path) -> None:
    registry = build_default_registry()
    server = _server(tmp_path / "a.jsonl", registry)

    class Late(EngineeringTool):
        name = "late_tool"
        description = "Registered after server construction."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            return {"late": True}

    registry.register(Late())

    async def action(client):
        names = [t.name for t in (await client.list_tools()).tools]
        return names, await client.call_tool("late_tool", {})

    names, result = _run(server, action)
    assert "late_tool" in names
    assert _body(result)["data"] == {"late": True}


# ---------------------------------------------------------------- raw JSON-RPC over /mcp


# MCPQ-21: an unknown JSON-RPC method returns a JSON-RPC error, not a crash.
def test_mcpq_21_unknown_method_is_jsonrpc_error(tmp_path: Path) -> None:
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")))
    with TestClient(app) as client:
        response = _rpc(client, "no/such/method")
        # The SDK validates against its request union and reports -32602, not the JSON-RPC -32601 (D16).
        assert response.json()["error"]["code"] in (-32601, -32602)
        assert client.get("/health").status_code == 200


# MCPQ-22: malformed JSON on /mcp is rejected with a JSON-RPC parse error and the server stays up.
def test_mcpq_22_malformed_json_rejected(tmp_path: Path) -> None:
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")))
    with TestClient(app) as client:
        response = client.post("/mcp", content=b'{"jsonrpc":', headers=HEADERS)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == -32700
        assert client.get("/health").status_code == 200


# MCPQ-23: tools/call without a tool name is an invalid-params error.
def test_mcpq_23_tools_call_without_name(tmp_path: Path) -> None:
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")))
    with TestClient(app) as client:
        response = _rpc(client, "tools/call", {"arguments": {}})
        assert response.json()["error"]["code"] == -32602


# MCPQ-24: non-object arguments are rejected without writing an audit line.
def test_mcpq_24_non_object_arguments_rejected(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"
    app = create_app(settings=Settings(audit_log_path=str(audit)))
    with TestClient(app) as client:
        response = _rpc(client, "tools/call", {"name": "get_work_item", "arguments": "WI-1001"})
        assert "error" in response.json()
    assert not audit.exists()


# MCPQ-25: REST and MCP calls on one app share one audit file with distinct ids.
def test_mcpq_25_rest_and_mcp_share_audit(tmp_path: Path) -> None:
    audit = tmp_path / "a.jsonl"
    app = create_app(settings=Settings(audit_log_path=str(audit)))
    with TestClient(app) as client:
        rest = client.post(
            "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
        )
        mcp = _rpc(
            client,
            "tools/call",
            {"name": "get_work_item", "arguments": {"work_item_id": "WI-1002"}},
        )
    lines = read_audit(audit)
    assert [line["invocation_id"] for line in lines] == [
        rest.json()["invocation_id"],
        mcp.json()["result"]["structuredContent"]["invocation_id"],
    ]


# MCPQ-26: a client reconnect gets a fresh working session (stateless HTTP).
def test_mcpq_26_stateless_http_repeat_calls(tmp_path: Path) -> None:
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")))
    with TestClient(app) as client:
        for _ in range(3):
            response = _rpc(
                client,
                "tools/call",
                {"name": "get_work_item", "arguments": {"work_item_id": "WI-1003"}},
            )
            assert response.json()["result"]["isError"] is False


# ---------------------------------------------------------------- stdio hygiene


def _stdio_proc(audit: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "shared_tool_gateway.mcp_stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"AUDIT_BACKEND": "jsonl", "AUDIT_LOG_PATH": str(audit), "PATH": ""},
    )


def _send(proc: subprocess.Popen, message: dict) -> None:
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()


INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "qa", "version": "1"},
    },
}


# MCPQ-27: stdout carries only JSON-RPC frames; logs go to stderr.
def test_mcpq_27_stdout_is_clean_jsonrpc(tmp_path: Path) -> None:
    proc = _stdio_proc(tmp_path / "a.jsonl")
    try:
        _send(proc, INIT)
        first = json.loads(proc.stdout.readline())
        assert first["id"] == 1 and "result" in first
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_work_item", "arguments": {"work_item_id": "WI-1001"}},
            },
        )
        second = json.loads(proc.stdout.readline())
        assert second["id"] == 2 and second["result"]["isError"] is False
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
    remaining = proc.stdout.read()
    assert all(json.loads(line) for line in remaining.splitlines() if line.strip())
    invocation = next(
        json.loads(line) for line in proc.stderr.read().splitlines() if "tool_invocation" in line
    )
    assert invocation["transport"] == "mcp-stdio"


# MCPQ-28: the server exits cleanly when the client closes stdin.
def test_mcpq_28_exits_when_stdin_closes(tmp_path: Path) -> None:
    proc = _stdio_proc(tmp_path / "a.jsonl")
    _send(proc, INIT)
    proc.stdout.readline()
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0


# MCPQ-29: POST to the bare /mcp path is served directly, with no redirect (D15).
def test_mcpq_29_bare_mcp_path_does_not_redirect(tmp_path: Path) -> None:
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    with TestClient(app) as client:
        for path in ("/mcp", "/mcp/"):
            response = client.post(path, json=body, headers=HEADERS, follow_redirects=False)
            assert response.status_code == 200, path
            assert "get_work_item" in {t["name"] for t in response.json()["result"]["tools"]}

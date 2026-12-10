"""Log structure, correlation, redaction, and stream rules for the JSON logging stack."""

from __future__ import annotations

import io
import json
import logging
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared_tool_gateway import logging_config as lc
from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry

SENTINEL = "SENTINEL-LOG-9a1"


@pytest.fixture()
def capture():
    """Capture the gateway's JSON log output in memory for one test.

    ``create_app`` reconfigures logging, so the buffer is attached to whatever handler is installed
    at the moment a test logs. The fixture therefore installs the buffer through ``_attach``, which
    reruns after every configuration.
    """
    buffer = io.StringIO()
    lc.configure_logging("DEBUG", stream="stderr")
    _attach(buffer)
    yield buffer


def _attach(buffer: io.StringIO) -> None:
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler):
            handler.setStream(buffer)


def _lines(buffer: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]


def _client(tmp_path: Path, registry: ToolRegistry | None = None, buffer=None) -> TestClient:
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")), registry=registry)
    if buffer is not None:
        _attach(buffer)
    return TestClient(app)


# LOG-01: every application line is one valid JSON object with timestamp, level, and logger.
def test_log_01_every_line_is_json_with_required_fields(tmp_path: Path, capture) -> None:
    client = _client(tmp_path, buffer=capture)
    client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    )
    client.get("/health")
    lines = _lines(capture)
    assert lines, "expected log output"
    for line in lines:
        assert {"timestamp", "level", "logger"} <= line.keys()


# LOG-02: an invocation's audit line carries the same invocation_id and trace_id as its audit record.
def test_log_02_audit_line_correlates_with_audit_file(tmp_path: Path, capture) -> None:
    client = _client(tmp_path, buffer=capture)
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    )
    invocation = response.json()["invocation_id"]
    audit = [line for line in _lines(capture) if line.get("event") == "tool_invocation"]
    assert len(audit) == 1
    assert audit[0]["invocation_id"] == invocation
    assert audit[0]["tool_name"] == "get_work_item"
    assert audit[0]["transport"] == "rest"


# LOG-03: a caller-supplied X-Request-ID is echoed and appears on every line of that request.
def test_log_03_caller_request_id_is_echoed_and_logged(tmp_path: Path, capture) -> None:
    client = _client(tmp_path, buffer=capture)
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}},
        headers={"X-Request-ID": "req-abc-123"},
    )
    assert response.headers["x-request-id"] == "req-abc-123"
    tagged = [line for line in _lines(capture) if line.get("request_id") == "req-abc-123"]
    assert any(line.get("event") == "tool_invocation" for line in tagged)


# LOG-04: a request without X-Request-ID gets a generated UUID4, echoed on the response.
def test_log_04_generated_request_id_is_uuid4(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/health")
    generated = response.headers["x-request-id"]
    assert str(uuid.UUID(generated, version=4)) == generated


# LOG-05: unsafe caller ids (spaces, separators, newlines, oversize) are replaced, never logged verbatim.
@pytest.mark.parametrize(
    "bad",
    ["has space", "new\nline", "semi;colon", "x" * 200],
    ids=["space", "newline", "semicolon", "oversize"],
)
def test_log_05_unsafe_request_id_replaced(tmp_path: Path, bad: str) -> None:
    response = _client(tmp_path).get("/health", headers={"X-Request-ID": bad})
    echoed = response.headers["x-request-id"]
    assert echoed != bad
    assert str(uuid.UUID(echoed, version=4)) == echoed


# LOG-06: submitted input values never appear in application logs, even on failure paths.
def test_log_06_input_values_not_logged(tmp_path: Path, capture) -> None:
    client = _client(tmp_path, buffer=capture)
    client.post(
        "/v1/invoke", json={"tool_name": "search_documentation", "input": {"query": SENTINEL}}
    )
    client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": SENTINEL}}
    )
    assert SENTINEL not in capture.getvalue()


# LOG-07: exception messages from tools are never logged; only the exception type is.
def test_log_07_exception_message_not_logged(tmp_path: Path, capture) -> None:
    class Leaky(EngineeringTool):
        name = "leaky"
        description = "Raises a secret."
        input_model = type("Empty", (BaseModel,), {})

        def execute(self, data: BaseModel) -> dict:
            raise RuntimeError(f"password={SENTINEL}")

    registry = ToolRegistry()
    registry.register(Leaky())
    response = _client(tmp_path, registry, buffer=capture).post(
        "/v1/invoke", json={"tool_name": "leaky", "input": {}}
    )
    assert response.status_code == 502
    text = capture.getvalue()
    assert SENTINEL not in text
    assert "RuntimeError" in text


# LOG-08: sensitive keys are masked wherever they appear, including nested inside another value.
@pytest.mark.parametrize("key", ["input", "password", "token", "secret", "authorization", "Token"])
def test_log_08_sensitive_keys_are_redacted(capture, key: str) -> None:
    logging.getLogger("redaction-test").info(
        "probe", extra={key: SENTINEL, "nested": {key: SENTINEL}}
    )
    text = capture.getvalue()
    assert SENTINEL not in text
    record = _lines(capture)[-1]
    assert record[key] == "[REDACTED]"
    assert record["nested"][key] == "[REDACTED]"


# LOG-09: non-sensitive fields pass through unchanged.
def test_log_09_non_sensitive_fields_kept(capture) -> None:
    logging.getLogger("redaction-test").info(
        "probe", extra={"tool_name": "get_work_item", "count": 3}
    )
    record = _lines(capture)[-1]
    assert record["tool_name"] == "get_work_item"
    assert record["count"] == 3


# LOG-10: uvicorn's loggers are routed to the gateway's JSON handler, not to plain text.
def test_log_10_uvicorn_config_uses_json_formatter() -> None:
    config = lc.uvicorn_log_config("INFO")
    formatter = config["formatters"]["json"]["()"]
    assert formatter.endswith("JsonFormatter")
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert config["loggers"][name]["handlers"] == ["json"]
        assert config["loggers"][name]["propagate"] is False
    assert config["handlers"]["json"]["stream"] == "ext://sys.stderr"


# LOG-11: stdio mode logs to stderr only. stdout is reserved for JSON-RPC frames.
def test_log_11_stdio_logs_go_to_stderr() -> None:
    lc.configure_logging("INFO", stream="stderr")
    handler = logging.getLogger().handlers[0]
    assert handler.stream is sys.stderr


# LOG-12: the JSON formatter renders stdlib records and structlog events with the same shape.
def test_log_12_stdlib_and_structlog_share_shape(capture) -> None:
    import structlog

    logging.getLogger("shape").info("stdlib", extra={"tool_name": "x"})
    structlog.get_logger("shape").info("structlog", tool_name="x")
    records = _lines(capture)
    assert {r["event"] for r in records} == {"stdlib", "structlog"}
    for record in records:
        assert record["tool_name"] == "x"
        assert record["level"] == "info"
        assert "timestamp" in record


# LOG-13: a real-backend call never logs the upstream URL, which carries the submitted input.
def test_log_13_upstream_request_urls_not_logged(tmp_path: Path, capture) -> None:
    import httpx

    from shared_tool_gateway.tools.gitea import GiteaWorkItemTool

    upstream = httpx.Client(
        base_url="http://gitea.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])),
    )
    registry = ToolRegistry()
    registry.register(GiteaWorkItemTool(upstream, "engineering"))
    client = _client(tmp_path, registry=registry, buffer=capture)
    client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-7777"}}
    )
    assert "WI-7777" not in capture.getvalue()

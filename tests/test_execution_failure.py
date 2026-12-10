from __future__ import annotations

from pathlib import Path

from conftest import read_audit
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry


class EmptyInput(BaseModel):
    pass


class BrokenTool(EngineeringTool):
    name = "broken_tool"
    description = "A test tool that simulates an upstream failure."
    input_model = EmptyInput

    def execute(self, data: BaseModel) -> dict:
        raise RuntimeError("simulated upstream failure")


def test_unexpected_execution_failure_is_normalized_and_audited(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit.jsonl"
    registry = ToolRegistry()
    registry.register(BrokenTool())
    app = create_app(
        settings=Settings(audit_log_path=str(audit_path)),
        registry=registry,
    )

    response = TestClient(app).post("/v1/invoke", json={"tool_name": "broken_tool", "input": {}})

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"
    event = read_audit(audit_path)[-1]
    assert event["outcome"] == "failure"
    assert event["error_code"] == "TOOL_EXECUTION_FAILED"

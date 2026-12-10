"""Regression tests for defects found by the QA plan (D1, D2, D3, D6, D8, D9, D12)."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import read_audit
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry
from shared_tool_gateway.tools import build_default_registry

SENTINEL = "SENTINEL-7f3"


class EmptyInput(BaseModel):
    pass


def _app_with(tool: EngineeringTool, audit_path: Path) -> TestClient:
    registry = ToolRegistry()
    registry.register(tool)
    return TestClient(
        create_app(settings=Settings(audit_log_path=str(audit_path)), registry=registry)
    )


def _tool(name: str, error: BaseException) -> EngineeringTool:
    class _Failing(EngineeringTool):
        input_model = EmptyInput
        description = "Test tool that raises."

        def execute(self, data: BaseModel) -> dict:
            raise error

    _Failing.name = name
    return _Failing()


# D1: only the tool's own not-found error maps to 404; data bugs are 502.
@pytest.mark.parametrize("error", [KeyError("tags"), IndexError("x")])
def test_data_errors_are_not_reported_as_missing_resources(error, tmp_path: Path) -> None:
    client = _app_with(_tool("data_bug", error), tmp_path / "a.jsonl")
    response = client.post("/v1/invoke", json={"tool_name": "data_bug", "input": {}})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"


# D3: router-level 404 and 405 use the common envelope.
def test_unknown_path_returns_error_envelope(client: TestClient) -> None:
    response = client.get("/v1/nothing")
    assert response.status_code == 404
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "ROUTE_NOT_FOUND"


def test_wrong_method_returns_error_envelope(client: TestClient) -> None:
    response = client.get("/v1/invoke")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_malformed_json_returns_invalid_request_without_invocation_id(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke", content=b'{"tool_name":', headers={"content-type": "application/json"}
    )
    body = response.json()
    assert response.status_code == 422
    assert body["error"]["code"] == "INVALID_REQUEST"
    assert "invocation_id" not in body


# D2: an audit write failure must not return an unrecorded success.
def test_unwritable_audit_path_withholds_result(tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    client = TestClient(
        create_app(settings=Settings(audit_log_path=str(blocker / "a.jsonl"))),
        raise_server_exceptions=False,
    )
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert "data" not in response.json()


# D6: a tool that does not satisfy the contract is rejected at registration.
def test_registration_rejects_tool_without_input_model() -> None:
    class NoModel(EngineeringTool):
        name = "no_model"
        description = "Missing input model."

        def execute(self, data: BaseModel) -> dict:
            return {}

    with pytest.raises(TypeError):
        ToolRegistry().register(NoModel())


def test_registration_rejects_empty_description() -> None:
    class NoDescription(EngineeringTool):
        name = "no_description"
        description = "   "
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            return {}

    with pytest.raises(ValueError):
        ToolRegistry().register(NoDescription())


# D8: only ASCII digits are accepted in work item IDs.
def test_work_item_id_rejects_non_ascii_digits(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={
            "tool_name": "get_work_item",
            "input": {"work_item_id": "WI-\u0661\u0660\u0660\u0661"},
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INPUT_VALIDATION_FAILED"


# EXEC-07: callers cannot mutate tool data held by the registry.
def test_returned_tool_data_is_isolated_from_later_calls() -> None:
    tool = build_default_registry().get("get_repository_info")
    first = tool.execute(tool.input_model(repository_id="payments-api"))
    first["branches"].append("tampered")
    second = tool.execute(tool.input_model(repository_id="payments-api"))
    assert "tampered" not in second["branches"]


# D12 / AUD-04c: exception text from a failing tool must not reach stdout logs.
def test_tool_exception_text_is_not_logged(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    class Leaky(EngineeringTool):
        name = "leaky"
        description = "Raises a message containing a secret."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            raise RuntimeError(f"password={SENTINEL}")

    client = _app_with(Leaky(), tmp_path / "a.jsonl")
    client.post("/v1/invoke", json={"tool_name": "leaky", "input": {}})
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out + captured.err
    assert SENTINEL not in (tmp_path / "a.jsonl").read_text()


# AUD-04a/b: sentinel placed in a successful input stays out of the audit file.
def test_submitted_input_is_not_audited(client: TestClient, tmp_path: Path) -> None:
    client.post(
        "/v1/invoke",
        json={"tool_name": "search_documentation", "input": {"query": SENTINEL}},
    )
    audit_file = Path(client.app.state.settings.audit_log_path)
    assert SENTINEL not in audit_file.read_text()
    assert read_audit(audit_file)[-1]["outcome"] == "success"


# FR-06: fail-closed applies to failure outcomes too, not just success.
@pytest.mark.parametrize(
    "request_body",
    [
        {"tool_name": "no_such_tool", "input": {}},
        {"tool_name": "get_work_item", "input": {"work_item_id": "bad"}},
        {"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}},
    ],
    ids=["tool_not_found", "input_validation_failed", "resource_not_found"],
)
def test_unrecorded_failures_are_withheld(request_body: dict, tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    client = TestClient(
        create_app(settings=Settings(audit_log_path=str(blocker / "a.jsonl"))),
        raise_server_exceptions=False,
    )
    response = client.post("/v1/invoke", json=request_body)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUDIT_UNAVAILABLE"

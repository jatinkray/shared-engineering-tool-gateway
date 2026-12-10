from __future__ import annotations

from pathlib import Path

from conftest import read_audit
from fastapi.testclient import TestClient


def test_health_check(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_discovery_returns_tool_purpose_and_input_schema(client: TestClient) -> None:
    response = client.get("/v1/tools")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 3
    tool = next(item for item in payload["tools"] if item["name"] == "get_work_item")
    assert "Retrieve the title" in tool["description"]
    assert "work_item_id" in tool["input_schema"]["properties"]


def test_get_tool_metadata(client: TestClient) -> None:
    response = client.get("/v1/tools/search_documentation")
    assert response.status_code == 200
    assert response.json()["name"] == "search_documentation"


def test_get_work_item_success(client: TestClient, audit_path: Path) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["data"]["title"] == "Add deployment health checks"
    assert payload["data"]["status"] == "In Progress"
    events = read_audit(audit_path)
    assert events[-1]["outcome"] == "success"
    assert events[-1]["tool_name"] == "get_work_item"


def test_repository_lookup_success(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_repository_info", "input": {"repository_id": "payments-api"}},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["default_branch"] == "main"
    assert "develop" in data["branches"]


def test_documentation_search_success(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "search_documentation", "input": {"query": "health checks", "limit": 3}},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total_matches"] >= 1
    assert data["results"][0]["id"] == "DOC-001"


def test_input_validation_is_consistent_and_audited(client: TestClient, audit_path: Path) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "not-an-id"}},
    )
    assert response.status_code == 422
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INPUT_VALIDATION_FAILED"
    assert payload["invocation_id"]
    assert read_audit(audit_path)[-1]["error_code"] == "INPUT_VALIDATION_FAILED"


def test_unknown_tool_returns_meaningful_error(client: TestClient, audit_path: Path) -> None:
    response = client.post("/v1/invoke", json={"tool_name": "delete_production", "input": {}})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "TOOL_NOT_FOUND"
    assert read_audit(audit_path)[-1]["error_code"] == "TOOL_NOT_FOUND"


def test_unknown_resource_returns_not_found(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_extra_tool_input_is_rejected(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={
            "tool_name": "get_work_item",
            "input": {"work_item_id": "WI-1001", "unexpected": "value"},
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INPUT_VALIDATION_FAILED"


def test_request_shape_errors_use_common_error_envelope(client: TestClient) -> None:
    response = client.post("/v1/invoke", json={"tool_name": "get_work_item"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"

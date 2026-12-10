"""Discovery, invocation envelope, and error contract cases from the test plan."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from conftest import read_audit
from fastapi.testclient import TestClient
from httpx import Response
from pydantic import BaseModel

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.data_store import load_sample_data
from shared_tool_gateway.registry import EngineeringTool
from shared_tool_gateway.tools import build_default_registry

TOOL_NAMES = ["get_repository_info", "get_work_item", "search_documentation"]
WORK_ITEM_REQUEST = {"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
MISSING_INPUT = {"tool_name": "get_work_item"}
EXTRA_KEY = {**WORK_ITEM_REQUEST, "x": 1}
MALFORMED_JSON = '{"tool_name":'
JSON_HEADERS = {"Content-Type": "application/json"}

INVOCATION_ERRORS = [
    ("TOOL_NOT_FOUND", 404, {"tool_name": "no_such_tool", "input": {}}),
    (
        "RESOURCE_NOT_FOUND",
        404,
        {"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}},
    ),
    ("INPUT_VALIDATION_FAILED", 422, {"tool_name": "get_work_item", "input": {}}),
    ("TOOL_EXECUTION_FAILED", 502, {"tool_name": "failing_tool", "input": {}}),
]
ROUTER_ERRORS = [
    ("/v1/tools/a%2Fb", 404, "ROUTE_NOT_FOUND"),
    ("/v1/nothing", 404, "ROUTE_NOT_FOUND"),
    ("/v1/invoke", 405, "METHOD_NOT_ALLOWED"),
]


@pytest.fixture
def failing_tool_client(audit_path: Path) -> TestClient:
    class EmptyInput(BaseModel):
        pass

    class FailingTool(EngineeringTool):
        name = "failing_tool"
        description = "Raise an exception to exercise the public error contract."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            raise RuntimeError("db password=X")

    registry = build_default_registry()
    registry.register(FailingTool())
    app = create_app(settings=Settings(audit_log_path=str(audit_path)), registry=registry)
    return TestClient(app)


def assert_error(response: Response, status: int, code: str) -> dict:
    assert response.status_code == status
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == code
    assert body["error"]["message"].strip()
    return body


def assert_invalid_request(response: Response) -> list[dict]:
    body = assert_error(response, 422, "INVALID_REQUEST")
    assert "invocation_id" not in body
    details = body["error"]["details"]
    assert isinstance(details, list) and details
    return details


def test_disc_01(client: TestClient) -> None:
    response = client.get("/v1/tools")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 3
    assert [tool["name"] for tool in body["tools"]] == TOOL_NAMES


def test_disc_02(client: TestClient) -> None:
    tools = client.get("/v1/tools").json()["tools"]
    assert tools
    for tool in tools:
        assert isinstance(tool["name"], str) and tool["name"]
        assert tool["description"].strip(), tool["name"]
        assert tool["read_only"] is True, tool["name"]
        assert isinstance(tool["input_schema"], dict), tool["name"]


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_disc_03(client: TestClient, name: str) -> None:
    entries = client.get("/v1/tools").json()["tools"]
    response = client.get(f"/v1/tools/{name}")
    assert response.status_code == 200
    assert response.json() == next(tool for tool in entries if tool["name"] == name)


def test_disc_04(client: TestClient) -> None:
    body = assert_error(client.get("/v1/tools/no_such_tool"), 404, "TOOL_NOT_FOUND")
    assert "invocation_id" not in body


def test_disc_05(client: TestClient) -> None:
    # DISC-05: Starlette decodes the slash before matching the route.
    body = assert_error(client.get("/v1/tools/a%2Fb"), 404, "ROUTE_NOT_FOUND")
    assert "invocation_id" not in body


def test_disc_06(client: TestClient) -> None:
    for tool in client.get("/v1/tools").json()["tools"]:
        properties = tool["input_schema"]["properties"]
        assert properties, tool["name"]
        for name, schema in properties.items():
            assert schema["description"].strip(), (tool["name"], name)


def test_disc_07(client: TestClient) -> None:
    schema = client.get("/v1/tools/get_work_item").json()["input_schema"]
    assert "work_item_id" in schema["required"]
    assert schema["additionalProperties"] is False


def test_disc_08(client: TestClient) -> None:
    properties = client.get("/v1/tools/search_documentation").json()["input_schema"]["properties"]
    limit = properties["limit"]
    assert (limit["default"], limit["minimum"], limit["maximum"]) == (5, 1, 10)
    query = properties["query"]
    assert (query["minLength"], query["maxLength"]) == (2, 200)


def test_disc_09(client: TestClient) -> None:
    first = client.get("/v1/tools")
    second = client.get("/v1/tools")
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


def test_disc_10(client: TestClient) -> None:
    body = assert_error(client.post("/v1/tools"), 405, "METHOD_NOT_ALLOWED")
    assert "invocation_id" not in body


def test_inv_01(client: TestClient) -> None:
    response = client.post("/v1/invoke", json=WORK_ITEM_REQUEST)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["tool_name"] == "get_work_item"
    assert body["data"] == load_sample_data()["work_items"]["WI-1001"]
    duration = body["meta"]["duration_ms"]
    assert type(duration) in (int, float) and duration >= 0


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "fields"),
    [
        (
            "get_repository_info",
            {"repository_id": "payments-api"},
            {"id": str, "name": str, "default_branch": str, "branches": list},
        ),
        (
            "get_work_item",
            {"work_item_id": "WI-1001"},
            {"id": str, "title": str, "description": str, "status": str},
        ),
        (
            "search_documentation",
            {"query": "health checks", "limit": 5},
            {"query": str, "total_matches": int, "results": list},
        ),
    ],
    ids=TOOL_NAMES,
)
def test_inv_02(client: TestClient, tool_name: str, tool_input: dict, fields: dict) -> None:
    response = client.post("/v1/invoke", json={"tool_name": tool_name, "input": tool_input})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    data = body["data"]
    assert {key: type(value) for key, value in data.items()} == fields
    if tool_name == "get_repository_info":
        assert data["branches"] and all(isinstance(branch, str) for branch in data["branches"])
    if tool_name == "search_documentation":
        assert data["results"]
        for result in data["results"]:
            assert {key: type(value) for key, value in result.items()} == {
                "id": str,
                "title": str,
                "summary": str,
                "tags": list,
            }
            assert all(isinstance(tag, str) for tag in result["tags"])


def test_inv_03(client: TestClient) -> None:
    details = assert_invalid_request(client.post("/v1/invoke", json=MISSING_INPUT))
    assert any(detail["field"].split(".")[-1] == "input" for detail in details)


def test_inv_04(client: TestClient) -> None:
    assert_invalid_request(client.post("/v1/invoke", json={"input": {}}))


def test_inv_05(client: TestClient) -> None:
    assert_invalid_request(client.post("/v1/invoke", json={"tool_name": "", "input": {}}))


def test_inv_06(client: TestClient, audit_path: Path) -> None:
    assert_invalid_request(client.post("/v1/invoke", json={"tool_name": "a" * 101, "input": {}}))
    assert read_audit(audit_path) == []


def test_inv_07(client: TestClient) -> None:
    response = client.post("/v1/invoke", json={"tool_name": "a" * 100, "input": {}})
    assert_error(response, 404, "TOOL_NOT_FOUND")


def test_inv_08(client: TestClient) -> None:
    # INV-08: Invocation does not strip whitespace from tool names.
    response = client.post("/v1/invoke", json={**WORK_ITEM_REQUEST, "tool_name": " get_work_item "})
    assert_error(response, 404, "TOOL_NOT_FOUND")


def test_inv_09(client: TestClient) -> None:
    # INV-09: Tool-name matching is case-sensitive.
    response = client.post("/v1/invoke", json={**WORK_ITEM_REQUEST, "tool_name": "GET_WORK_ITEM"})
    assert_error(response, 404, "TOOL_NOT_FOUND")


def test_inv_10(client: TestClient) -> None:
    assert_invalid_request(client.post("/v1/invoke", json=EXTRA_KEY))


@pytest.mark.parametrize(
    "tool_input", ["WI-1001", ["WI-1001"], 1001, None], ids=["string", "array", "number", "null"]
)
def test_inv_11(client: TestClient, tool_input: object) -> None:
    # INV-11: A non-object input fails envelope validation, before tool validation.
    assert_invalid_request(
        client.post("/v1/invoke", json={**WORK_ITEM_REQUEST, "input": tool_input})
    )


def test_inv_12(client: TestClient) -> None:
    response = client.post("/v1/invoke", content=MALFORMED_JSON, headers=JSON_HEADERS)
    details = assert_invalid_request(response)
    assert any(detail["type"] == "json_invalid" for detail in details)


@pytest.mark.parametrize("content", ["[]", ""], ids=["array", "empty"])
def test_inv_13(client: TestClient, content: str) -> None:
    assert_invalid_request(client.post("/v1/invoke", content=content, headers=JSON_HEADERS))


def test_inv_14(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke", content=json.dumps(WORK_ITEM_REQUEST), headers={"Content-Type": "text/plain"}
    )
    assert_invalid_request(response)


def test_inv_15(client: TestClient) -> None:
    response = client.post("/v1/invoke", json={**WORK_ITEM_REQUEST, "input": {}})
    body = assert_error(response, 422, "INPUT_VALIDATION_FAILED")
    assert body["invocation_id"]
    assert any(
        detail["field"] == "work_item_id" and detail["message"] == "Field required"
        for detail in body["error"]["details"]
    )


def test_inv_16(client: TestClient) -> None:
    first = client.post("/v1/invoke", json=WORK_ITEM_REQUEST)
    second = client.post("/v1/invoke", json=WORK_ITEM_REQUEST)
    assert first.status_code == second.status_code == 200
    first_body, second_body = first.json(), second.json()
    assert first_body["data"] == second_body["data"]
    assert first_body["invocation_id"] and second_body["invocation_id"]
    assert first_body["invocation_id"] != second_body["invocation_id"]


@pytest.mark.parametrize(
    ("code", "status", "request_body"),
    INVOCATION_ERRORS,
    ids=[case[0] for case in INVOCATION_ERRORS],
)
def test_err_01a(
    failing_tool_client: TestClient, audit_path: Path, code: str, status: int, request_body: dict
) -> None:
    body = assert_error(failing_tool_client.post("/v1/invoke", json=request_body), status, code)
    assert body["invocation_id"]
    (event,) = read_audit(audit_path)
    assert event["invocation_id"] == body["invocation_id"]


@pytest.mark.parametrize(
    "content",
    [
        json.dumps(MISSING_INPUT),
        MALFORMED_JSON,
        json.dumps(EXTRA_KEY),
        json.dumps({**WORK_ITEM_REQUEST, "input": []}),
    ],
    ids=["missing-input", "malformed-json", "extra-key", "non-object-input"],
)
def test_err_01b(client: TestClient, content: str) -> None:
    assert_invalid_request(client.post("/v1/invoke", content=content, headers=JSON_HEADERS))


@pytest.mark.parametrize(("path", "status", "code"), ROUTER_ERRORS)
def test_err_01c(client: TestClient, path: str, status: int, code: str) -> None:
    body = assert_error(client.get(path), status, code)
    assert "invocation_id" not in body


@pytest.mark.parametrize(
    ("code", "status", "request_body"),
    [*INVOCATION_ERRORS, ("INVALID_REQUEST", 422, MISSING_INPUT)],
    ids=[case[0] for case in INVOCATION_ERRORS] + ["INVALID_REQUEST"],
)
def test_err_02(
    failing_tool_client: TestClient, code: str, status: int, request_body: dict
) -> None:
    response = failing_tool_client.post("/v1/invoke", json=request_body)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code


def test_err_03(failing_tool_client: TestClient) -> None:
    response = failing_tool_client.post(
        "/v1/invoke", json={"tool_name": "failing_tool", "input": {}}
    )
    body = assert_error(response, 502, "TOOL_EXECUTION_FAILED")
    assert body["error"]["message"] == "The tool could not complete the request."
    assert not re.search(r"\bX\b", response.text)
    assert "db password" not in response.text
    assert "traceback" not in response.text.lower()


def test_err_08(client: TestClient) -> None:
    assert_error(client.get("/v1/nothing"), 404, "ROUTE_NOT_FOUND")


def test_err_09(client: TestClient) -> None:
    assert_error(client.get("/v1/invoke"), 405, "METHOD_NOT_ALLOWED")


def test_err_12(failing_tool_client: TestClient, tmp_path: Path) -> None:
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    error_section = readme.split("### Error codes\n", 1)[1].split("\n### ", 1)[0]
    documented_codes = set(
        re.findall(r"^\|\s*\d+\s*\|\s*`([^`]+)`\s*\|", error_section, re.MULTILINE)
    )

    blocker = tmp_path / "blocked"
    blocker.touch()
    unwritable_client = TestClient(
        create_app(settings=Settings(audit_log_path=str(blocker / "audit.jsonl")))
    )
    responses = [
        *(
            failing_tool_client.post("/v1/invoke", json=payload)
            for _, _, payload in INVOCATION_ERRORS
        ),
        *(failing_tool_client.get(path) for path, _, _ in ROUTER_ERRORS),
        failing_tool_client.get("/v1/tools/no_such_tool"),
        failing_tool_client.post("/v1/invoke", json=MISSING_INPUT),
        # An undecodable JSON body can take a different framework error path from malformed JSON syntax.
        failing_tool_client.post(
            "/v1/invoke", content=b'{"tool_name":"\xff"}', headers=JSON_HEADERS
        ),
        unwritable_client.post("/v1/invoke", json=WORK_ITEM_REQUEST),
    ]
    runtime_codes = {response.json()["error"]["code"] for response in responses}
    assert documented_codes == runtime_codes

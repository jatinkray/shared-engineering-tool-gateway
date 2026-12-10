from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.data_store import load_sample_data
from shared_tool_gateway.tools import build_default_registry

ALL_DOCUMENTS = "health pipeline secrets branching incident"


def _invoke(client: TestClient, tool_name: str, **inputs: object) -> Response:
    return client.post("/v1/invoke", json={"tool_name": tool_name, "input": inputs})


def _work_item(client: TestClient, value: object) -> Response:
    return _invoke(client, "get_work_item", work_item_id=value)


def _repository(client: TestClient, value: str) -> Response:
    return _invoke(client, "get_repository_info", repository_id=value)


def _search(client: TestClient, query: str, **options: object) -> Response:
    return _invoke(client, "search_documentation", query=query, **options)


def _success(response: Response) -> dict:
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    return payload["data"]


def _error(response: Response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    return payload["error"]


def _invalid(response: Response) -> dict:
    return _error(response, 422, "INPUT_VALIDATION_FAILED")


def _not_found(response: Response) -> None:
    _error(response, 404, "RESOURCE_NOT_FOUND")


@pytest.mark.parametrize("work_item_id", ["WI-1001", "WI-1002", "WI-1003"])
def test_val_wi_01(client: TestClient, work_item_id: str) -> None:
    assert _success(_work_item(client, work_item_id))["id"] == work_item_id


@pytest.mark.parametrize(
    "value",
    [
        "wi-1001",
        "WI-100",
        "WI-10010",
        "WI1001",
        "WI_1001",
        "WI-1001A",
        "XWI-1001",
        "WI-1001 extra",
        "WI-",
        "",
        "   ",
    ],
)
def test_val_wi_02(client: TestClient, value: str) -> None:
    _invalid(_work_item(client, value))


@pytest.mark.parametrize("value", ["WI-0000", "WI-9999"])
def test_val_wi_03(client: TestClient, value: str) -> None:
    _not_found(_work_item(client, value))


def test_val_wi_04(client: TestClient) -> None:
    assert _success(_work_item(client, "  WI-1001\n"))["id"] == "WI-1001"


@pytest.mark.parametrize("value", [1001, True, ["WI-1001"]])
def test_val_wi_05(client: TestClient, value: object) -> None:
    error = _invalid(_work_item(client, value))
    assert error["details"][0]["type"] == "string_type"


def test_val_wi_06(client: TestClient) -> None:
    _invalid(_work_item(client, "WI-١٠٠١"))


def test_val_wi_07(client: TestClient) -> None:
    # VAL-WI-07: The work item prefix accepts ASCII, not fullwidth letters.
    _invalid(_work_item(client, "ＷＩ-1001"))


def test_val_wi_08(client: TestClient) -> None:
    _invalid(_work_item(client, "W" * 10_000))


@pytest.mark.parametrize(
    ("wrap_input", "field", "code"),
    [
        (True, "work_item_id", "INPUT_VALIDATION_FAILED"),
        (False, "body.input", "INVALID_REQUEST"),
    ],
    ids=["tool-input", "request-envelope"],
)
def test_val_wi_09(client: TestClient, wrap_input: bool, field: str, code: str) -> None:
    value = "WI-MARK9"
    response = client.post(
        "/v1/invoke",
        json={
            "tool_name": "get_work_item",
            "input": {"work_item_id": value} if wrap_input else value,
        },
    )
    error = _error(response, 422, code)
    assert any(detail["field"] == field and detail["message"] for detail in error["details"])
    assert value not in response.text


@pytest.mark.parametrize("repository_id", ["payments-api", "platform-infra"])
def test_val_repo_01(client: TestClient, repository_id: str) -> None:
    assert _success(_repository(client, repository_id))["id"] == repository_id


def test_val_repo_02(client: TestClient) -> None:
    _invalid(_repository(client, "a"))


def test_val_repo_03(client: TestClient) -> None:
    _not_found(_repository(client, "ab"))


def test_val_repo_04(client: TestClient) -> None:
    max_length = "a" + "b" * 39
    _not_found(_repository(client, max_length))
    _invalid(_repository(client, max_length + "b"))


@pytest.mark.parametrize(
    "value",
    [
        "Payments-API",
        "payments_api",
        "-payments",
        "1payments",
        "payments api",
        "payments/api",
        "payments.api",
        "",
    ],
)
def test_val_repo_05(client: TestClient, value: str) -> None:
    _invalid(_repository(client, value))


@pytest.mark.parametrize("value", ["../etc", "payments-api/../x"])
def test_val_repo_06(client: TestClient, value: str) -> None:
    _invalid(_repository(client, value))


@pytest.mark.parametrize("value", ["a-", "payments-"])
def test_val_repo_07(client: TestClient, value: str) -> None:
    _not_found(_repository(client, value))


def test_val_repo_08(client: TestClient) -> None:
    assert _success(_repository(client, " payments-api "))["id"] == "payments-api"


def test_val_repo_09(client: TestClient) -> None:
    _not_found(_repository(client, "unknown-repo"))


def test_val_doc_01(client: TestClient) -> None:
    data = _success(_search(client, "health checks"))
    assert data["total_matches"] >= 1
    assert data["results"][0]["id"] == "DOC-001"


@pytest.mark.parametrize("query", ["a", "  a  "])
def test_val_doc_02(client: TestClient, query: str) -> None:
    _invalid(_search(client, query))


def test_val_doc_03(client: TestClient) -> None:
    _success(_search(client, "ab"))


@pytest.mark.parametrize("query", ["", "   "])
def test_val_doc_04(client: TestClient, query: str) -> None:
    _invalid(_search(client, query))


def test_val_doc_05(client: TestClient) -> None:
    _success(_search(client, "ab" * 100))
    _invalid(_search(client, "ab" * 100 + "a"))


@pytest.mark.parametrize("limit", [0, 11])
def test_val_doc_06(client: TestClient, limit: int) -> None:
    _invalid(_search(client, ALL_DOCUMENTS, limit=limit))


@pytest.mark.parametrize("limit", [1, 10])
def test_val_doc_07(client: TestClient, limit: int) -> None:
    data = _success(_search(client, ALL_DOCUMENTS, limit=limit))
    assert len(data["results"]) == min(limit, data["total_matches"])


def test_val_doc_08(audit_path: Path) -> None:
    sample = load_sample_data()
    documents = sample["documentation"]
    # The stock corpus has only five documents, so an omitted cap would go unnoticed.
    documents.append({**documents[0], "id": "DOC-006"})
    app = create_app(
        settings=Settings(audit_log_path=str(audit_path)),
        registry=build_default_registry(sample),
    )
    with TestClient(app) as client:
        data = _success(_search(client, ALL_DOCUMENTS))
    assert data["total_matches"] == 6
    assert len(data["results"]) == 5


@pytest.mark.parametrize(
    ("limit", "status"), [("3", 200), (3.0, 200), (3.5, 422), (None, 422), ("abc", 422)]
)
def test_val_doc_09(client: TestClient, limit: object, status: int) -> None:
    response = _search(client, ALL_DOCUMENTS, limit=limit)
    if status == 200:
        assert len(_success(response)["results"]) == 3
    else:
        _invalid(response)


def test_val_doc_10(client: TestClient) -> None:
    data = _success(_search(client, "keep", limit=1))
    assert len(data["results"]) == 1
    assert data["total_matches"] == 3


def test_val_doc_11(client: TestClient) -> None:
    uppercase = _success(_search(client, "HEALTH CHECKS"))
    lowercase = _success(_search(client, "health checks"))
    assert uppercase["results"] == lowercase["results"]
    assert uppercase["total_matches"] == lowercase["total_matches"]


def test_val_doc_12(client: TestClient) -> None:
    tabbed = _success(_search(client, "health\tchecks"))
    spaced = _success(_search(client, "health checks"))
    assert tabbed["total_matches"] == 2
    assert tabbed["results"] == spaced["results"]


def test_val_doc_13(client: TestClient) -> None:
    # VAL-DOC-13: No matches is a successful search, not a not-found error.
    data = _success(_search(client, "zzzzqq"))
    assert data["total_matches"] == 0
    assert data["results"] == []


def test_val_doc_14(client: TestClient) -> None:
    # VAL-DOC-14: Search finds substrings inside words, not just whole terms.
    data = _success(_search(client, "pipe"))
    assert "DOC-002" in {result["id"] for result in data["results"]}


@pytest.mark.parametrize(
    "query",
    ["(.*)", "<script>", "%%", "**", "''", '""', "\\\\"],
    ids=["regex", "tag", "percent", "asterisk", "single-quote", "double-quote", "backslash"],
)
def test_val_doc_15(client: TestClient, query: str) -> None:
    # VAL-DOC-15: special characters are literal, so these multi-character queries return zero matches.
    data = _success(_search(client, query))
    assert data["total_matches"] == 0
    assert data["results"] == []


@pytest.mark.parametrize(
    "query",
    ["%", "*", "'", '"', "\\"],
    ids=["percent", "asterisk", "single-quote", "double-quote", "backslash"],
)
def test_val_doc_15_single_char_rejected(client: TestClient, query: str) -> None:
    # VAL-DOC-15 single-char inputs fall under VAL-DOC-02 (min length 2), so they return 422.
    response = _search(client, query)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INPUT_VALIDATION_FAILED"


def test_val_doc_16(client: TestClient) -> None:
    data = _success(_search(client, "健康"))
    assert data["total_matches"] == 0
    assert data["results"] == []


def test_val_doc_17(client: TestClient) -> None:
    # VAL-DOC-17: Repeating the only term does not change match count or order.
    repeated = _success(_search(client, "ci ci"))
    single = _success(_search(client, "ci"))
    assert repeated["total_matches"] == single["total_matches"]
    assert repeated["results"] == single["results"]


def test_val_doc_18(client: TestClient) -> None:
    data = _success(_search(client, "  HeAlTh checks\n"))
    assert data["query"] == "HeAlTh checks"

from __future__ import annotations

import json
import logging
import tomllib
from pathlib import Path

import pytest
from conftest import read_audit
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared_tool_gateway import __version__
from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.data_store import load_sample_data
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry
from shared_tool_gateway.tools import build_default_registry


@pytest.fixture(autouse=True)
def _jsonl_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    # The default audit backend is postgres, which needs a database. These tests read settings or
    # build apps without one, so they use the file sink.
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")


REPO_ROOT = Path(__file__).resolve().parents[1]
WORK_ITEM_REQUEST = {"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}


class TextInput(BaseModel):
    text: str


class TextTool(EngineeringTool):
    description = "Convert text to uppercase."

    def execute(self, data: TextInput) -> dict:
        return {"uppercase": data.text.upper()}


class UppercaseTool(TextTool):
    name = "uppercase"
    input_model = TextInput


@pytest.fixture
def project_version():
    with (REPO_ROOT / "pyproject.toml").open("rb") as config:
        return tomllib.load(config)["project"]["version"]


def invoke(client, payload=WORK_ITEM_REQUEST):
    response = client.post("/v1/invoke", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def search_documents(documents):
    registry = build_default_registry(
        data={"work_items": {}, "repositories": {}, "documentation": documents}
    )
    tool = registry.get("search_documentation")
    return tool.execute(tool.input_model(query="pipeline"))


def test_exec_01():
    assert [tool.name for tool in build_default_registry().list_tools()] == [
        "get_repository_info",
        "get_work_item",
        "search_documentation",
    ]


def test_exec_02():
    work_items = load_sample_data()["work_items"]
    assert work_items
    for item in work_items.values():
        assert {"id", "title", "description", "status"} <= item.keys()
        assert item["status"] in {"To Do", "In Progress", "Done"}


def test_exec_03():
    repositories = load_sample_data()["repositories"]
    assert repositories
    for repository in repositories.values():
        assert repository["default_branch"] in repository["branches"]


def test_exec_04():
    documents = load_sample_data()["documentation"]
    assert documents
    for document in documents:
        assert {"id", "title", "summary", "content", "tags"} <= document.keys()
        assert isinstance(document["tags"], list)
    assert len({document["id"] for document in documents}) == len(documents)


def test_exec_05():
    assert search_documents([]) == {"query": "pipeline", "total_matches": 0, "results": []}


def test_exec_06():
    # EXEC-06: Missing documentation fails during registry construction, before any call.
    with pytest.raises(KeyError, match="documentation"):
        build_default_registry(data={"work_items": {}, "repositories": {}})


@pytest.mark.parametrize(
    "tool_name, payload, list_path",
    [
        ("get_repository_info", {"repository_id": "payments-api"}, ("branches",)),
        ("search_documentation", {"query": "pipeline"}, ("results", 0, "tags")),
    ],
)
def test_exec_07(tool_name, payload, list_path):
    tool = build_default_registry().get(tool_name)
    data = tool.input_model.model_validate(payload)

    def returned_list():
        value = tool.execute(data)
        for key in list_path:
            value = value[key]
        return value

    first = returned_list()
    original = first.copy()
    first.append("local mutation")
    assert returned_list() == original


def test_exec_08():
    documents = [
        {"id": doc_id, "title": "pipeline", "summary": "", "content": "", "tags": []}
        for doc_id in ("DOC-002", "DOC-001")
    ]
    result = search_documents(documents)
    assert [doc["id"] for doc in result["results"]] == ["DOC-001", "DOC-002"]


def test_exec_09():
    documents = [
        {"id": "DOC-001", "title": "pipeline", "summary": "", "content": "", "tags": []},
        {
            "id": "DOC-002",
            "title": "pipeline",
            "summary": "",
            "content": "pipeline pipeline",
            "tags": [],
        },
    ]
    result = search_documents(documents)
    assert [doc["id"] for doc in result["results"]] == ["DOC-002", "DOC-001"]


def test_reg_01():
    registry = ToolRegistry()
    tool = UppercaseTool()
    registry.register(tool)
    assert registry.get(tool.name) is tool


def test_reg_02():
    registry = ToolRegistry()
    registry.register(UppercaseTool())
    with pytest.raises(ValueError, match="already registered"):
        registry.register(UppercaseTool())


@pytest.mark.parametrize("name", ["GetTool", "get-tool", "1tool", "_tool", "", "tool name"])
def test_reg_03(name):
    tool = UppercaseTool()
    tool.name = name
    with pytest.raises(ValueError):
        ToolRegistry().register(tool)


@pytest.mark.parametrize("name", ["a", "tool_2"])
def test_reg_04(name):
    registry = ToolRegistry()
    tool = UppercaseTool()
    tool.name = name
    registry.register(tool)
    assert registry.get(name) is tool


def test_reg_05():
    class MissingExecute(EngineeringTool):
        name = "missing_execute"
        description = "Tool without an implementation."
        input_model = TextInput

    with pytest.raises(TypeError, match="execute"):
        MissingExecute()


def test_reg_06(audit_path):
    registry = ToolRegistry()
    registry.register(UppercaseTool())
    client = TestClient(
        create_app(settings=Settings(audit_log_path=str(audit_path)), registry=registry)
    )
    discovery = client.get("/v1/tools")
    assert discovery.status_code == 200
    assert [tool["name"] for tool in discovery.json()["tools"]] == ["uppercase"]
    result = invoke(client, {"tool_name": "uppercase", "input": {"text": "hello"}})
    assert result["data"] == {"uppercase": "HELLO"}


def test_reg_07():
    tool = TextTool()
    tool.name = "missing_input_model"
    with pytest.raises(TypeError, match="input_model"):
        ToolRegistry().register(tool)


def test_reg_08():
    tool = TextTool()
    tool.input_model = TextInput
    with pytest.raises(AttributeError, match="name"):
        ToolRegistry().register(tool)


def test_reg_09(audit_path):
    # REG-09: Discovery reports the read_only flag without blocking invocation.
    registry = ToolRegistry()
    tool = UppercaseTool()
    tool.read_only = False
    registry.register(tool)
    client = TestClient(
        create_app(settings=Settings(audit_log_path=str(audit_path)), registry=registry)
    )
    discovery = client.get("/v1/tools/uppercase")
    assert discovery.status_code == 200
    assert discovery.json()["read_only"] is False
    result = invoke(client, {"tool_name": "uppercase", "input": {"text": "hello"}})
    assert result["data"] == {"uppercase": "HELLO"}


def test_reg_10(tmp_path):
    # REG-10: Default app registries and audit destinations are independent.
    first_path = tmp_path / "first.jsonl"
    second_path = tmp_path / "second.jsonl"
    first = create_app(settings=Settings(audit_log_path=str(first_path)))
    second = create_app(settings=Settings(audit_log_path=str(second_path)))
    first.state.tool_registry.register(UppercaseTool())
    first_client, second_client = TestClient(first), TestClient(second)

    assert first_client.get("/v1/tools/uppercase").status_code == 200
    assert second_client.get("/v1/tools/uppercase").status_code == 404
    first_result = invoke(first_client)
    second_result = invoke(second_client)
    assert [row["invocation_id"] for row in read_audit(first_path)] == [
        first_result["invocation_id"]
    ]
    assert [row["invocation_id"] for row in read_audit(second_path)] == [
        second_result["invocation_id"]
    ]


def test_ops_01(client, project_version):
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json() == {
        "status": "ok",
        "service": "shared-engineering-tool-gateway",
        "version": project_version,
    }
    assert health.json()["version"] == __version__


def test_ops_02(monkeypatch, audit_path, caplog):
    # OPS-02: WARNING suppresses the INFO event without suppressing the audit write.
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("AUDIT_LOG_PATH", str(audit_path))
    monkeypatch.delenv("PORT", raising=False)
    with caplog.at_level(logging.INFO):
        result = invoke(TestClient(create_app()))
    assert not any(record.getMessage() == "tool_invocation" for record in caplog.records)
    (event,) = read_audit(audit_path)
    assert event["invocation_id"] == result["invocation_id"]
    assert event["outcome"] == "success"


def test_ops_03(audit_path):
    audit_path.parent.touch()
    client = TestClient(create_app(settings=Settings(audit_log_path=str(audit_path))))
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"


def test_ops_04(client):
    assert client.get("/docs").status_code == 200
    openapi = client.get("/openapi.json")
    assert openapi.status_code == 200
    assert {"/v1/invoke", "/v1/tools", "/health"} <= openapi.json()["paths"].keys()


def test_mnt_01(client):
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    payload = json.loads(readme.split("curl -s ", 1)[1].split("-d '", 1)[1].split("'", 1)[0])
    example = readme.split("Example success envelope:", 1)[1].split("```json", 1)[1]
    documented = json.loads(example.split("```", 1)[0])
    actual = invoke(client, payload)
    assert (
        actual.keys() == documented.keys() == {"ok", "invocation_id", "tool_name", "data", "meta"}
    )
    assert actual["ok"] is True


def test_pkg_04(client, project_version):
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    health_example = readme.split("### Health", 1)[1].split("```json", 1)[1].split("```", 1)[0]
    assert project_version == __version__ == json.loads(health_example)["version"]
    assert client.get("/health").json()["version"] == project_version


def test_mnt_05(client):
    invoke(client)
    assert not (REPO_ROOT / Path("var")).exists()

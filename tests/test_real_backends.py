"""Real-backend adapters, driven by httpx.MockTransport: no network, so they run in the full suite.

Each test pins a consumer-visible contract: the same output shape as the sample backend, upstream
404 mapped to RESOURCE_NOT_FOUND, other upstream faults mapped to TOOL_EXECUTION_FAILED without
leaking the upstream body, and fail-fast configuration.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.registry import ResourceNotFoundError, ToolRegistry
from shared_tool_gateway.tools import build_default_registry
from shared_tool_gateway.tools.documentation import SearchDocumentationInput
from shared_tool_gateway.tools.gitea import GiteaRepositoryTool, GiteaWorkItemTool
from shared_tool_gateway.tools.meilisearch import MeiliDocumentationTool
from shared_tool_gateway.tools.repository import GetRepositoryInfoInput
from shared_tool_gateway.tools.work_item import GetWorkItemInput


@pytest.fixture(autouse=True)
def _jsonl_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    # The default audit backend is postgres, which needs a database. These tests read settings or
    # build apps without one, so they use the file sink.
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")


LEAK = "UPSTREAM-SECRET-41c"

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> httpx.Client:
    return httpx.Client(base_url="http://upstream.test", transport=httpx.MockTransport(handler))


def _issue(title: str, *, state: str = "open", labels: tuple[str, ...] = ()) -> dict:
    return {
        "title": title,
        "body": "Body text",
        "state": state,
        "labels": [{"name": n} for n in labels],
    }


# REAL-01: an exact WI- key wins over a longer key that the substring search also returns.
def test_real_01_work_item_requires_exact_key() -> None:
    issues = [
        _issue("WI-10011: Decoy"),
        _issue("WI-1001: Add health checks", labels=("In Progress",)),
    ]
    tool = GiteaWorkItemTool(_client(lambda r: httpx.Response(200, json=issues)), "engineering")
    item = tool.execute(GetWorkItemInput(work_item_id="WI-1001"))
    assert item == {
        "id": "WI-1001",
        "title": "Add health checks",
        "description": "Body text",
        "status": "In Progress",
    }


# REAL-02: without a status label, the issue state decides; only the decoy match is not a hit.
@pytest.mark.parametrize(("state", "expected"), [("open", "To Do"), ("closed", "Done")])
def test_real_02_work_item_status_from_state(state: str, expected: str) -> None:
    tool = GiteaWorkItemTool(
        _client(lambda r: httpx.Response(200, json=[_issue("WI-1002: Rotate", state=state)])),
        "engineering",
    )
    assert tool.execute(GetWorkItemInput(work_item_id="WI-1002"))["status"] == expected


def test_real_02b_work_item_only_decoy_is_not_found() -> None:
    tool = GiteaWorkItemTool(
        _client(lambda r: httpx.Response(200, json=[_issue("WI-10011: x")])), "e"
    )
    with pytest.raises(ResourceNotFoundError):
        tool.execute(GetWorkItemInput(work_item_id="WI-1001"))


# REAL-03: branches are collected across every page, not just the first.
def test_real_03_repository_walks_all_branch_pages() -> None:
    names = [f"b{i:03d}" for i in range(73)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/branches"):
            page = int(request.url.params["page"])
            limit = int(request.url.params["limit"])
            chunk = names[(page - 1) * limit : page * limit]
            return httpx.Response(200, json=[{"name": n} for n in chunk])
        return httpx.Response(200, json={"name": "payments-api", "default_branch": "main"})

    repo = GiteaRepositoryTool(_client(handler), "engineering").execute(
        GetRepositoryInfoInput(repository_id="payments-api")
    )
    assert repo["branches"] == names
    assert repo["default_branch"] == "main"


# REAL-04: an upstream 404 on the repository is the gateway's RESOURCE_NOT_FOUND.
def test_real_04_repository_404_is_not_found() -> None:
    tool = GiteaRepositoryTool(_client(lambda r: httpx.Response(404, text=LEAK)), "engineering")
    with pytest.raises(ResourceNotFoundError, match="payments-api"):
        tool.execute(GetRepositoryInfoInput(repository_id="payments-api"))


# REAL-05: search returns the sample backend's shape, and no matches is empty, not an error.
def test_real_05_search_shape_and_empty_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["q"]
        if query == "zzzz":
            return httpx.Response(200, json={"hits": [], "estimatedTotalHits": 0})
        hit = {"id": "DOC-001", "title": "Health", "summary": "S", "tags": ["health"]}
        return httpx.Response(200, json={"hits": [hit], "estimatedTotalHits": 3})

    tool = MeiliDocumentationTool(_client(handler), "documentation")
    found = tool.execute(SearchDocumentationInput(query="health", limit=1))
    assert found == {
        "query": "health",
        "total_matches": 3,
        "results": [{"id": "DOC-001", "title": "Health", "summary": "S", "tags": ["health"]}],
    }
    assert tool.execute(SearchDocumentationInput(query="zzzz")) == {
        "query": "zzzz",
        "total_matches": 0,
        "results": [],
    }


def _gateway(tmp_path: Path, registry: ToolRegistry) -> TestClient:
    return TestClient(
        create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")), registry=registry)
    )


def _registry(*tools) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry


# REAL-06: upstream faults become a 502 envelope, and the upstream body never reaches the consumer.
@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(500, text=LEAK),
        lambda r: httpx.Response(200, text=f"<html>{LEAK}</html>"),
        lambda r: httpx.Response(200, json={"unexpected": LEAK}),
        # A missing index is a deployment fault, so search must not report "not found".
        lambda r: httpx.Response(404, text=LEAK),
    ],
    ids=["http-500", "not-json", "wrong-shape", "missing-index"],
)
def test_real_06_search_upstream_fault_is_502_without_leak(
    tmp_path: Path, handler: Handler
) -> None:
    client = _gateway(
        tmp_path, _registry(MeiliDocumentationTool(_client(handler), "documentation"))
    )
    response = client.post(
        "/v1/invoke", json={"tool_name": "search_documentation", "input": {"query": "health"}}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert LEAK not in response.text
    assert LEAK not in (tmp_path / "a.jsonl").read_text(encoding="utf-8")


# REAL-07: a timeout or refused connection is a 502, not a hang or a 500.
@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout("slow"), httpx.ConnectError("refused")], ids=["timeout", "refused"]
)
def test_real_07_transport_failure_is_502(tmp_path: Path, error: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    client = _gateway(tmp_path, _registry(GiteaWorkItemTool(_client(handler), "engineering")))
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"


# REAL-08: the real backend publishes the same tool names and input schemas as the sample backend.
def test_real_08_real_and_sample_publish_identical_contracts() -> None:
    real = build_default_registry(
        settings=Settings(tool_backend="real", gitea_url="http://g.test", meili_url="http://m.test")
    )
    sample = build_default_registry()
    assert [t.metadata() for t in real.list_tools()] == [t.metadata() for t in sample.list_tools()]


# REAL-09: a half-configured real backend fails at startup, naming what is missing.
def test_real_09_real_backend_requires_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOL_BACKEND", "real")
    monkeypatch.delenv("GITEA_URL", raising=False)
    monkeypatch.setenv("MEILI_URL", "http://m.test")
    with pytest.raises(ValueError, match="GITEA_URL"):
        Settings.from_env()


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("TOOL_BACKEND", "live", "TOOL_BACKEND"),
        ("TOOL_HTTP_TIMEOUT", "0", "greater"),
        ("TOOL_HTTP_TIMEOUT", "x", "number"),
    ],
)
def test_real_10_backend_settings_are_validated(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, message: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=message):
        Settings.from_env()


# REAL-11: credentials never appear in the settings repr, which can end up in logs or tracebacks.
def test_real_11_secrets_hidden_from_repr() -> None:
    settings = Settings(gitea_token="tok-secret", meili_key="key-secret")
    assert "tok-secret" not in repr(settings)
    assert "key-secret" not in repr(settings)


# REAL-12: the token can come from a file (compose secret); the env var wins when both are set.
def test_real_12_token_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    token_file = tmp_path / "gitea_token"
    token_file.write_text("from-file\n", encoding="utf-8")
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    monkeypatch.setenv("GITEA_TOKEN_FILE", str(token_file))
    assert Settings.from_env().gitea_token == "from-file"
    monkeypatch.setenv("GITEA_TOKEN", "from-env")
    assert Settings.from_env().gitea_token == "from-env"


def test_real_12b_unreadable_token_file_fails_at_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GITEA_TOKEN", raising=False)
    monkeypatch.setenv("GITEA_TOKEN_FILE", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="GITEA_TOKEN_FILE could not be read") as error:
        Settings.from_env()
    assert str(tmp_path) not in str(error.value)

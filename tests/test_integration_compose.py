"""Integration tests against the docker compose stack (real Gitea, Meilisearch, and parqtel).

Local only, by design. They are skipped unless GATEWAY_URL is set:

    docker compose up -d --build
    GATEWAY_URL=http://localhost:8000 PARQTEL_URL=http://localhost:8080 pytest -m integration

Each test asserts what the stack adds over the unit tests: data really comes from the seeded
backends, upstream misses surface as gateway 404s, and telemetry lands in parqtel queryable by PromQL.
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

GATEWAY = os.getenv("GATEWAY_URL", "")
PARQTEL = os.getenv("PARQTEL_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GATEWAY, reason="set GATEWAY_URL to run against the compose stack"),
]


def invoke(tool: str, payload: dict) -> httpx.Response:
    return httpx.post(
        f"{GATEWAY}/v1/invoke", json={"tool_name": tool, "input": payload}, timeout=15
    )


# INT-01: a work item comes from Gitea, with status taken from its label or closed state.
@pytest.mark.parametrize(("item", "status"), [("WI-1001", "In Progress"), ("WI-1003", "Done")])
def test_int_01_work_item_from_gitea(item: str, status: str) -> None:
    response = invoke("get_work_item", {"work_item_id": item})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == item
    assert data["status"] == status


# INT-02: every seeded branch is returned, and an unknown repository is the gateway's 404.
def test_int_02_repository_from_gitea() -> None:
    found = invoke("get_repository_info", {"repository_id": "payments-api"}).json()["data"]
    assert found["default_branch"] == "main"
    assert set(found["branches"]) == {"main", "develop", "feature/health-checks", "release/2.4"}
    missing = invoke("get_repository_info", {"repository_id": "no-such-repo"})
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


# INT-03: Meilisearch tolerates typos, which the sample backend's substring match cannot.
def test_int_03_search_tolerates_typos() -> None:
    data = invoke("search_documentation", {"query": "helth chcks", "limit": 3}).json()["data"]
    assert data["results"][0]["id"] == "DOC-001"


# INT-04: invocation metrics reach parqtel under Prometheus names, queryable by PromQL.
@pytest.mark.skipif(not PARQTEL, reason="set PARQTEL_URL to check telemetry ingestion")
def test_int_04_metrics_queryable_in_parqtel() -> None:
    query = 'gateway_tool_invocations_total{tool_name="get_work_item",outcome="success"}'
    invoke("get_work_item", {"work_item_id": "WI-1001"})
    # The SDK exports every 10s; allow two export intervals plus ingestion.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        body = httpx.get(f"{PARQTEL}/api/v1/query", params={"query": query}, timeout=10).json()
        if body.get("status") == "success" and body["data"]["result"]:
            assert float(body["data"]["result"][0]["value"][1]) >= 1
            return
        time.sleep(2)
    pytest.fail("gateway_tool_invocations_total did not appear in parqtel within 30s")

"""Integration tests against the docker compose stack (real Gitea, Meilisearch, and parqtel).

Local only, by design. They are skipped unless GATEWAY_URL is set:

    docker compose up -d --build
    GATEWAY_URL=http://localhost:8000 PARQTEL_URL=http://localhost:8080 pytest -m integration

Each test asserts what the stack adds over the unit tests: data really comes from the seeded
backends, upstream misses surface as gateway 404s, and telemetry lands in parqtel queryable by PromQL.
"""

from __future__ import annotations

import json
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


def _eventually(check, timeout: float = 45):
    """Poll ``check`` until it returns a truthy value.

    Exporters batch for up to 10s, and rate() needs two counter samples, so a counter first seen on
    a fresh stack has a rate only after its second export.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(2)
    return None


# INT-05: an invocation's log line reaches parqtel with the same trace id as its audit line.
@pytest.mark.skipif(not PARQTEL, reason="set PARQTEL_URL to check telemetry ingestion")
def test_int_05_log_joins_trace_in_parqtel() -> None:
    response = invoke("get_work_item", {"work_item_id": "WI-1002"})
    invocation_id = response.json()["invocation_id"]
    now = int(time.time())

    def find():
        body = httpx.get(
            f"{PARQTEL}/api/v1/logs",
            params={
                # search= only matches the body; attributes are filtered inside the selector.
                "query": (
                    '{service.name="shared-engineering-tool-gateway", '
                    f'invocation_id="{invocation_id}"}}'
                ),
                "start": now - 300,
                "end": now + 60,
                "limit": 5,
            },
            timeout=10,
        ).json()
        logs = [log for log in body["data"]["logs"] if log["body"] == "tool_invocation"]
        return logs[0] if logs else None

    log = _eventually(find)
    assert log, "the tool_invocation log line did not reach parqtel within 30s"
    trace_id = bytes(log["trace_id"]).hex()
    assert trace_id != "0" * 32

    def span_names():
        spans = httpx.get(
            f"{PARQTEL}/v1/traces/search",
            params={"trace_id": trace_id, "start": now - 300, "end": now + 60},
            timeout=10,
        ).json()["data"]["spans"]
        return {span["operation_name"] for span in spans}

    # Logs and spans export in separate batches, so the span can land after the log.
    def has_invoke_span() -> bool:
        return "gateway.invoke" in span_names()

    assert _eventually(has_invoke_span), "the log's trace has no gateway.invoke span within 30s"


GRAFANA = os.getenv("GRAFANA_URL", "")
GRAFANA_AUTH = ("admin", os.getenv("GRAFANA_ADMIN_PASSWORD", "local-dev-grafana-pass"))


# INT-06: every panel of the provisioned dashboard returns data through Grafana for the gateway.
@pytest.mark.skipif(not GRAFANA, reason="set GRAFANA_URL to check the Grafana dashboard")
@pytest.mark.skipif(not PARQTEL, reason="set PARQTEL_URL; panel data comes from parqtel")
def test_int_06_every_dashboard_panel_returns_data() -> None:
    for tool in ("get_work_item", "get_repository_info", "search_documentation"):
        payload = {
            "get_work_item": {"work_item_id": "WI-1001"},
            "get_repository_info": {"repository_id": "payments-api"},
            "search_documentation": {"query": "health"},
        }[tool]
        invoke(tool, payload)
    invoke("get_work_item", {"work_item_id": "WI-9999"})

    # On a fresh stack, parqtel returns a rate only once a counter has three samples (~30-40s at
    # the 10s export interval). Wait for that once, on the same service and grouping the rate panels
    # use: other services (the faults gateway) or other tools can be ready while this one is not.
    def rate_ready() -> bool:
        body = httpx.get(
            f"{PARQTEL}/api/v1/query",
            params={
                "query": "sum by (tool_name) (rate(gateway_tool_invocations_total"
                '{service.name="shared-engineering-tool-gateway"}[1m]))'
            },
            timeout=10,
        ).json()
        tools = {r["metric"].get("tool_name") for r in body.get("data", {}).get("result", [])}
        return {"get_work_item", "get_repository_info", "search_documentation"} <= tools

    assert _eventually(rate_ready, timeout=90), "no invocation rate in parqtel within 90s"
    dashboard = httpx.get(
        f"{GRAFANA}/api/dashboards/uid/shared-tool-gateway", auth=GRAFANA_AUTH, timeout=10
    ).json()["dashboard"]
    # Panels that are empty by design when nothing has gone wrong.
    may_be_empty = {"Warnings and errors"}

    def rows(target: dict) -> int:
        # Read the clock per attempt: a window fixed before polling ends before later exports land.
        now = int(time.time() * 1000)
        raw = json.dumps(target)
        for key, value in {
            "$service": "shared-engineering-tool-gateway",
            # Longest form first, so "$tool" does not consume the prefix of "${tool:regex}".
            "${tool:regex}": ".*",
            "$tool": ".*",
            "$__rate_interval": "1m",
            "$__range": "3600s",
            "${__from:date:seconds}": str(now // 1000 - 3600),
            "${__to:date:seconds}": str(now // 1000 + 60),
        }.items():
            raw = raw.replace(key, value)
        result = httpx.post(
            f"{GRAFANA}/api/ds/query",
            json={"from": str(now - 3_600_000), "to": str(now), "queries": [json.loads(raw)]},
            auth=GRAFANA_AUTH,
            timeout=30,
        ).json()["results"]["A"]
        assert not result.get("error"), result.get("error")
        return sum(len(f["data"]["values"][0]) for f in result["frames"] if f["data"]["values"])

    panels = [p for p in dashboard["panels"] if p["type"] != "row"]
    assert panels
    for panel in panels:
        if panel["title"] in may_be_empty:
            continue
        counted = _eventually(lambda panel=panel: rows(panel["targets"][0]))
        assert counted, f"panel {panel['title']!r} returned no data"

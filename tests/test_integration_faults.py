"""Fault-injection tests against the compose `faults` profile (gateway on :8001, upstreams = WireMock).

Local only. Skipped unless FAULTS_GATEWAY_URL is set:

    docker compose --profile faults up -d --build
    FAULTS_GATEWAY_URL=http://localhost:8001 pytest -m integration tests/test_integration_faults.py

Unlike the MockTransport unit tests, these go through a real network hop, a real timeout, and a real
TCP reset, in the built container image. Every fault must surface as the gateway's 502 envelope,
quickly, and without the upstream body reaching the consumer or the audit log.
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

GATEWAY = os.getenv("FAULTS_GATEWAY_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GATEWAY, reason="set FAULTS_GATEWAY_URL to run the fault profile"),
]

# Stub bodies all contain this marker (compose/wiremock/mappings/faults.json).
LEAK = "FAULT-BODY"


@pytest.mark.parametrize(
    ("tool", "payload"),
    [
        ("get_work_item", {"work_item_id": "WI-5000"}),  # upstream 500
        ("get_work_item", {"work_item_id": "WI-5001"}),  # 3s delay > 1s TOOL_HTTP_TIMEOUT
        ("get_work_item", {"work_item_id": "WI-5002"}),  # TCP connection reset
        ("get_work_item", {"work_item_id": "WI-5003"}),  # 200 with an HTML body
        ("get_repository_info", {"repository_id": "payments-api"}),  # upstream 503
        ("search_documentation", {"query": "health"}),  # upstream 429
    ],
    ids=["http-500", "timeout", "conn-reset", "non-json", "http-503", "http-429"],
)
def test_fault_upstream_failure_is_502_envelope(tool: str, payload: dict) -> None:
    started = time.monotonic()
    response = httpx.post(
        f"{GATEWAY}/v1/invoke", json={"tool_name": tool, "input": payload}, timeout=15
    )
    elapsed = time.monotonic() - started
    assert response.status_code == 502
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "TOOL_EXECUTION_FAILED"
    assert body["invocation_id"]
    assert LEAK not in response.text
    # The 1s timeout bounds the slow stub; a hang would mean the timeout is not applied.
    assert elapsed < 5


def test_fault_gateway_stays_healthy_after_faults() -> None:
    httpx.post(
        f"{GATEWAY}/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-5001"}},
        timeout=15,
    )
    assert httpx.get(f"{GATEWAY}/health", timeout=5).json()["status"] == "ok"

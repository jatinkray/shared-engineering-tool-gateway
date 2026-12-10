"""Schema-driven contract tests for the four gateway endpoints.

Generated requests come from the app's OpenAPI schema (via Schemathesis) and are sent in-process through
``TestClient``. Every response must satisfy two rules:

1. No unhandled server error. A 5xx is allowed only as one of the documented envelope codes
   (``TOOL_EXECUTION_FAILED`` 502, ``AUDIT_UNAVAILABLE`` 503).
2. Every 4xx/5xx JSON response follows the gateway envelope: ``ok`` is false and ``error.code`` is set.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from schemathesis.openapi import from_asgi

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings

DOCUMENTED_SERVER_ERRORS = {"TOOL_EXECUTION_FAILED", "AUDIT_UNAVAILABLE"}
ENDPOINTS = {"/health", "/v1/tools", "/v1/tools/{tool_name}", "/v1/invoke"}


def _setup(tmp_path: Path):
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "audit.jsonl")))
    return app, from_asgi("/openapi.json", app), TestClient(app)


def _operations(schema):
    return [result.ok() for result in schema.get_all_operations()]


def _send(client: TestClient, case) -> object:
    kwargs = case.as_transport_kwargs()
    return client.request(
        kwargs["method"],
        kwargs["url"],
        headers=kwargs.get("headers"),
        params=kwargs.get("params"),
        json=kwargs.get("json"),
    )


def _violations(response) -> str | None:
    """Return a description of a contract violation, or None if the response is acceptable."""
    body = _json(response)
    if response.status_code >= 500:
        code = (body or {}).get("error", {}).get("code")
        if code not in DOCUMENTED_SERVER_ERRORS:
            return f"unhandled {response.status_code} (code={code})"
    elif (
        response.status_code >= 400
        and "json" in response.headers.get("content-type", "")
        and (not body or body.get("ok") is not False or not body.get("error", {}).get("code"))
    ):
        return f"envelope violated on {response.status_code}: {response.text[:160]}"
    return None


def _json(response):
    try:
        return json.loads(response.text)
    except ValueError:
        return None


# CONTRACT-01: the published schema lists exactly the four documented endpoints.
def test_contract_01_schema_lists_the_four_endpoints(tmp_path: Path) -> None:
    _, schema, _ = _setup(tmp_path)
    assert {op.path for op in _operations(schema)} == ENDPOINTS


# CONTRACT-02: generated requests never produce an unhandled 5xx or a broken error envelope.
@pytest.mark.parametrize("path", sorted(ENDPOINTS))
def test_contract_02_generated_requests_honor_contract(tmp_path: Path, path: str) -> None:
    _, schema, client = _setup(tmp_path)
    operation = next(op for op in _operations(schema) if op.path == path)
    failures: list[str] = []

    @given(operation.as_strategy())
    @settings(max_examples=50, deadline=None, suppress_health_check=list(HealthCheck))
    def run(case):
        problem = _violations(_send(client, case))
        if problem:
            failures.append(f"{case.method} {case.path}: {problem}")

    run()
    assert not failures, "\n".join(failures[:10])


# CONTRACT-03: the discovery and health endpoints succeed for every generated request.
@pytest.mark.parametrize("path", ["/health", "/v1/tools"])
def test_contract_03_read_endpoints_always_200(tmp_path: Path, path: str) -> None:
    _, schema, client = _setup(tmp_path)
    operation = next(op for op in _operations(schema) if op.path == path)
    statuses: set[int] = set()

    @given(operation.as_strategy())
    @settings(max_examples=25, deadline=None, suppress_health_check=list(HealthCheck))
    def run(case):
        statuses.add(_send(client, case).status_code)

    run()
    assert statuses == {200}

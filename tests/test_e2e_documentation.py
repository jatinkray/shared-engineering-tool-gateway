"""End-to-end documentation search against the Meilisearch preseed (compose/seed/documentation.json).

Local only. Skipped unless GATEWAY_URL is set:

    docker compose up -d --build
    GATEWAY_URL=http://localhost:8000 pytest -m integration tests/test_e2e_documentation.py

Every request goes client -> gateway (REST or MCP) -> Meilisearch, so these pin what a consumer sees:
ranking on the seeded corpus, synonyms and typo tolerance from the seeded index settings, limits,
validation, and the result shape. Expected ids come from the preseed file, read at import time, so a
change to the corpus that breaks a scenario fails loudly here.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

GATEWAY = os.getenv("GATEWAY_URL", "")
MEILI = os.getenv("MEILI_URL", "http://localhost:7700")
MEILI_AUTH = {"Authorization": f"Bearer {os.getenv('MEILI_KEY', 'local-dev-meili-key')}"}
PRESEED = json.loads(
    (Path(__file__).resolve().parents[1] / "compose/seed/documentation.json").read_text(
        encoding="utf-8"
    )
)
DOCS = {doc["id"]: doc for doc in PRESEED["documents"]}

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not GATEWAY, reason="set GATEWAY_URL to run against the compose stack"),
]


def search(query: str, limit: int | None = None) -> httpx.Response:
    payload: dict = {"query": query}
    if limit is not None:
        payload["limit"] = limit
    return httpx.post(
        f"{GATEWAY}/v1/invoke",
        json={"tool_name": "search_documentation", "input": payload},
        timeout=15,
    )


def ids(query: str, limit: int | None = None) -> list[str]:
    response = search(query, limit)
    assert response.status_code == 200, response.text
    return [hit["id"] for hit in response.json()["data"]["results"]]


# E2E-DOC-01: the index holds exactly the preseed corpus, so a rerun of the seed converges.
def test_e2e_doc_01_index_matches_preseed() -> None:
    # Read the index directly: a stale document that no query happens to return still fails here.
    response = httpx.get(
        f"{MEILI}/indexes/documentation/documents",
        params={"limit": 1000, "fields": "id"},
        headers=MEILI_AUTH,
        timeout=15,
    )
    assert response.status_code == 200, response.text
    assert {doc["id"] for doc in response.json()["results"]} == set(DOCS)
    # The seed's staging index is removed after the swap.
    staging = httpx.get(f"{MEILI}/indexes/documentation_next", headers=MEILI_AUTH, timeout=15)
    assert staging.status_code == 404


# E2E-DOC-02: a topic query ranks the document about that topic first.
@pytest.mark.parametrize(
    ("query", "expected_first"),
    [
        ("readiness probe", "DOC-006"),
        ("liveness probe anti-patterns", "DOC-007"),
        ("postmortem", "DOC-015"),
        ("secret rotation", "DOC-027"),
        ("rate limiting backoff", "DOC-018"),
        ("schema migrations", "DOC-024"),
        ("model context protocol", "DOC-033"),
        ("grafana dashboard", "DOC-035"),
        ("conventional commits", "DOC-021"),
        ("flaky test", "DOC-031"),
    ],
)
def test_e2e_doc_02_topic_ranks_first(query: str, expected_first: str) -> None:
    assert ids(query)[0] == expected_first


# E2E-DOC-03: seeded synonyms let consumers search with common abbreviations.
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("k8s readiness", "DOC-006"),  # k8s -> kubernetes
        ("cve scanning", "DOC-010"),  # cve -> vulnerability
        ("otel tracing", "DOC-012"),  # otel -> opentelemetry
    ],
)
def test_e2e_doc_03_synonyms(query: str, expected: str) -> None:
    assert expected in ids(query)


# E2E-DOC-04: misspelled queries still find the right document (seeded typo tolerance).
@pytest.mark.parametrize(
    ("query", "expected_first"),
    [("helth chcks", "DOC-001"), ("postmortm", "DOC-015"), ("kubernets readines", "DOC-006")],
)
def test_e2e_doc_04_typos(query: str, expected_first: str) -> None:
    assert ids(query)[0] == expected_first


# E2E-DOC-05: a broad term returns every matching document, and total_matches counts beyond limit.
def test_e2e_doc_05_total_matches_counts_beyond_limit() -> None:
    body = search("incident", limit=1).json()["data"]
    assert len(body["results"]) == 1
    assert body["total_matches"] >= 3
    assert {"DOC-005", "DOC-014", "DOC-015"} <= set(ids("incident", limit=10))


# E2E-DOC-06: limit is honoured at both bounds, and the default is 5.
@pytest.mark.parametrize(("limit", "expected"), [(1, 1), (10, 8), (None, 5)])
def test_e2e_doc_06_limit(limit: int | None, expected: int) -> None:
    assert len(ids("operations", limit)) == expected


# E2E-DOC-07: no match is an empty 200, not an error.
def test_e2e_doc_07_no_match_is_empty_success() -> None:
    response = search("zzqqxx")
    assert response.status_code == 200
    assert response.json()["data"] == {"query": "zzqqxx", "total_matches": 0, "results": []}


# E2E-DOC-08: each result has the published shape and matches the preseed record.
def test_e2e_doc_08_result_shape_matches_preseed() -> None:
    results = search("grafana dashboard").json()["data"]["results"]
    assert results
    for hit in results:
        assert set(hit) == {"id", "title", "summary", "tags"}
        doc = DOCS[hit["id"]]
        assert (hit["title"], hit["summary"], hit["tags"]) == (
            doc["title"],
            doc["summary"],
            doc["tags"],
        )


# E2E-DOC-09: invalid input is rejected by the gateway before it reaches Meilisearch.
@pytest.mark.parametrize(
    "payload",
    [{"query": "a"}, {"query": "health", "limit": 0}, {"query": "health", "limit": 11}, {}],
    ids=["query-too-short", "limit-0", "limit-11", "query-missing"],
)
def test_e2e_doc_09_validation(payload: dict) -> None:
    response = httpx.post(
        f"{GATEWAY}/v1/invoke",
        json={"tool_name": "search_documentation", "input": payload},
        timeout=15,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INPUT_VALIDATION_FAILED"


# E2E-DOC-10: query syntax characters are searched as text, never as an error.
@pytest.mark.parametrize("query", ['"(.*) <script> %', "health AND 'x'", "\\\\ ; DROP"])
def test_e2e_doc_10_special_characters(query: str) -> None:
    response = search(query)
    assert response.status_code == 200
    assert response.json()["ok"] is True


# E2E-DOC-11: MCP returns the same ranking as REST for the same query.
def test_e2e_doc_11_mcp_matches_rest() -> None:
    query = {"query": "secret rotation", "limit": 3}
    rpc = httpx.post(
        f"{GATEWAY}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "search_documentation", "arguments": query},
        },
        headers={"Accept": "application/json, text/event-stream"},
        timeout=15,
    ).json()["result"]
    assert rpc["isError"] is False
    mcp_ids = [hit["id"] for hit in rpc["structuredContent"]["data"]["results"]]
    assert mcp_ids == ids(query["query"], query["limit"])

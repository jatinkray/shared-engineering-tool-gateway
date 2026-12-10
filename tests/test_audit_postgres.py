"""Postgres audit sink: a write is committed before record returns, and a failed write is an OSError.

The fake-pool tests run in the unit suite with no network. The live test needs a real database:

    AUDIT_TEST_DATABASE_URL=postgresql://postgres:x@localhost:5432/postgres pytest -m integration
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager

import psycopg
import pytest
from fastapi.testclient import TestClient

from shared_tool_gateway.app import create_app
from shared_tool_gateway.audit import AuditWriteError, PostgresAuditSink
from shared_tool_gateway.config import Settings

EVENT = {
    "invocation_id": "11111111-1111-1111-1111-111111111111",
    "event_type": "tool_invocation",
    "tool_name": "get_work_item",
    "outcome": "success",
}


class _FakeConn:
    def __init__(self, fail: Exception | None) -> None:
        self.fail = fail
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()) -> None:
        if self.fail is not None:
            raise self.fail
        self.statements.append((sql, params))


class _FakePool:
    def __init__(self, fail: Exception | None = None) -> None:
        self.conn = _FakeConn(fail)
        self.closed = False

    @contextmanager
    def connection(self):
        yield self.conn

    def close(self) -> None:
        self.closed = True


def test_record_inserts_the_event_as_jsonb() -> None:
    pool = _FakePool()
    PostgresAuditSink(pool).record(EVENT)
    (sql, params) = pool.conn.statements[0]
    assert sql.startswith("INSERT INTO invocation_audit")
    assert params == (EVENT["invocation_id"], json.dumps(EVENT))


def test_record_failure_is_an_oserror_without_the_driver_message() -> None:
    # The driver message can echo the connection string, so only the exception type is kept.
    secret = "postgresql://user:hunter2@db/audit"
    sink = PostgresAuditSink(_FakePool(fail=psycopg.OperationalError(secret)))
    with pytest.raises(AuditWriteError) as info:
        sink.record(EVENT)
    assert isinstance(info.value, OSError)
    assert "hunter2" not in str(info.value)
    assert "OperationalError" in str(info.value)


def test_unreachable_database_fails_the_request_closed() -> None:
    # A Postgres outage must answer 503 AUDIT_UNAVAILABLE, not a 500 and not a success.
    class _DownSink:
        def record(self, event):
            raise AuditWriteError("audit write failed: OperationalError")

    client = TestClient(create_app(settings=Settings(), audit_sink=_DownSink()))
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert "data" not in response.json()


@pytest.mark.integration
def test_live_postgres_row_is_committed_and_readable() -> None:
    url = os.getenv("AUDIT_TEST_DATABASE_URL", "")
    if not url:
        pytest.skip("set AUDIT_TEST_DATABASE_URL to run against a live Postgres")
    sink = PostgresAuditSink.open(url)
    event = {**EVENT, "invocation_id": str(uuid.uuid4())}
    try:
        sink.record(event)
        # A separate connection proves the row was committed, not just written in-session.
        with psycopg.connect(url) as conn:
            row = conn.execute(
                "SELECT event FROM invocation_audit WHERE invocation_id = %s",
                (event["invocation_id"],),
            ).fetchone()
        assert row is not None and row[0]["tool_name"] == "get_work_item"
    finally:
        sink.close()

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


class _GatedSink:
    """Blocks the first write until released; later writes return at once."""

    def __init__(self) -> None:
        import threading

        self.gate = threading.Event()
        self.entered = threading.Event()
        self._first = True
        self._lock = threading.Lock()

    def record(self, event: dict) -> None:
        with self._lock:
            first, self._first = self._first, False
        if first:
            self.entered.set()
            assert self.gate.wait(timeout=10), "gate never released"


def test_slow_audit_write_does_not_block_other_requests() -> None:
    # A delayed database write must hold only its own request. Another request on the same event
    # loop has to answer while the slow write is still waiting, on both the success and the
    # failure paths (the failure path awaits the audit write too).
    import asyncio

    import httpx

    sink = _GatedSink()
    app = create_app(settings=Settings(), audit_sink=sink)
    body_ok = {"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    body_bad = {"tool_name": "get_work_item", "input": {"work_item_id": "bad"}}

    async def run() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            slow = asyncio.create_task(client.post("/v1/invoke", json=body_ok))
            # Wait until the slow write is inside the sink, holding a worker thread.
            while not sink.entered.is_set():
                await asyncio.sleep(0.01)
            # A validation failure needs its own audit write; it must complete while the slow one
            # is still blocked.
            fast = await asyncio.wait_for(client.post("/v1/invoke", json=body_bad), timeout=5)
            assert not slow.done(), "slow request finished before its write was released"
            sink.gate.set()
            slow_response = await asyncio.wait_for(slow, timeout=10)
            return fast.status_code, slow_response.status_code

    assert asyncio.run(run()) == (422, 200)

"""Invocation audit sinks.

A sink's ``record`` returns only once the event is durably stored, or raises. The service withholds
the result when ``record`` raises, so a sink must never return early (for example by queueing the
event for a background exporter): that would answer a request whose audit event can still be lost.

Errors are raised as ``AuditWriteError``, an ``OSError``, which the service already treats as a
failed audit write.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

logger = logging.getLogger("shared_tool_gateway.audit")


class AuditWriteError(OSError):
    """The event could not be durably stored."""


class AuditSink(Protocol):
    def record(self, event: dict[str, Any]) -> None: ...


class JsonlAuditSink:
    """Append events to a local JSONL file. Single-process only: use Postgres across replicas."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self._lock = Lock()

    def record(self, event: dict[str, Any]) -> None:
        line = json.dumps(event, default=str, separators=(",", ":"))
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")
        # Audit fields become top-level JSON keys, so a log line correlates directly with its audit
        # line.
        logger.info("tool_invocation", extra=event)


_TABLE = """
CREATE TABLE IF NOT EXISTS invocation_audit (
    id           bigserial PRIMARY KEY,
    invocation_id text        NOT NULL,
    recorded_at  timestamptz NOT NULL DEFAULT now(),
    event        jsonb       NOT NULL
)
"""


class PostgresAuditSink:
    """One row per event in a shared table. Each ``record`` commits before it returns."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @classmethod
    def open(cls, url: str) -> PostgresAuditSink:
        """Connect, and create the table if it is missing. Raises ``AuditWriteError`` on failure."""
        from psycopg_pool import ConnectionPool  # imported here so JSONL-only runs need no driver

        pool = ConnectionPool(url, min_size=1, max_size=8, open=False, timeout=5)
        try:
            pool.open(wait=True, timeout=10)
            with pool.connection() as conn:
                conn.execute(_TABLE)
        except Exception as exc:
            pool.close()
            raise AuditWriteError(f"audit database unavailable: {type(exc).__name__}") from exc
        return cls(pool)

    def record(self, event: dict[str, Any]) -> None:
        try:
            with self._pool.connection() as conn:
                conn.execute(
                    "INSERT INTO invocation_audit (invocation_id, event) VALUES (%s, %s)",
                    (event["invocation_id"], json.dumps(event, default=str)),
                )
        except Exception as exc:
            # Only the exception type: the driver message can echo the connection string.
            raise AuditWriteError(f"audit write failed: {type(exc).__name__}") from exc
        logger.info("tool_invocation", extra=event)

    def close(self) -> None:
        self._pool.close()


def build_audit_sink(settings: Any) -> AuditSink:
    """Pick the sink the settings name. Postgres connects here, so a bad URL fails at startup."""
    if settings.audit_backend == "postgres":
        return PostgresAuditSink.open(settings.audit_database_url)
    return JsonlAuditSink(settings.audit_log_path)

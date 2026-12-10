"""Append-only JSONL invocation audit sink."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from threading import Lock
from typing import Any

logger = logging.getLogger("shared_tool_gateway.audit")


class JsonlAuditSink:
    """Persist invocation metadata without recording tool input payloads."""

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

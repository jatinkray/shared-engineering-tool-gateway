"""Structured JSON logging for the gateway, the HTTP server, and the stdio server.

Application logs use the stdlib ``logging`` API. ``structlog`` is layered on top so that request
context (``request_id``, ``invocation_id``, ``tool_name``, ``transport``) bound with
``contextvars`` appears on every line emitted while that context is active. A redaction step
masks sensitive keys before rendering.

Stream rules: logs go to stderr by default. The MCP stdio server must keep stdout reserved for
JSON-RPC frames, so it never asks for stdout.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Mapping, MutableMapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Literal

import structlog

Transport = Literal["rest", "mcp-http", "mcp-stdio"]

REDACTED_KEYS = frozenset({"input", "password", "token", "secret", "authorization"})
REDACTED_VALUE = "[REDACTED]"

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
_transport: ContextVar[str | None] = ContextVar("transport", default=None)


def bind_request_id(request_id: str) -> None:
    """Attach a request id to the current context. Used by the HTTP middleware."""
    _request_id.set(request_id)


def current_request_id() -> str | None:
    return _request_id.get()


def bind_transport(transport: Transport) -> None:
    """Attach the transport name (rest, mcp-http, mcp-stdio) to the current context."""
    _transport.set(transport)


def _redact(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> dict[str, Any]:
    """Mask sensitive keys at any depth so submitted values or secrets never reach a log line."""

    def scrub(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                key: (REDACTED_VALUE if str(key).lower() in REDACTED_KEYS else scrub(item))
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    result: dict[str, Any] = scrub(dict(event_dict))
    return result


def _add_request_id(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    request_id = _request_id.get()
    if request_id is not None and "request_id" not in event_dict:
        event_dict["request_id"] = request_id
    transport = _transport.get()
    if transport is not None and "transport" not in event_dict:
        event_dict["transport"] = transport
    return event_dict


def _add_timestamp(
    _: Any, __: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    event_dict["timestamp"] = datetime.now(UTC).isoformat()
    return event_dict


class JsonFormatter(logging.Formatter):
    """Render one record as a single JSON object.

    Handles two record shapes. A stdlib record contributes its message and its ``extra``
    fields. A structlog event arrives as a mapping in ``record.msg`` (structlog's
    ``wrap_for_formatter``), and its keys are already the output fields. Both paths apply the
    same request-id binding and redaction.
    """

    RESERVED = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}

    def event(self, record: logging.LogRecord) -> dict[str, Any]:
        """The redacted event dict for one record. The OTLP log handler exports the same fields."""
        if isinstance(record.msg, Mapping):
            event: dict[str, Any] = dict(record.msg)
            event.pop("_record", None)
            event.pop("_from_structlog", None)
        else:
            event = {"event": record.getMessage()}
            for key, value in record.__dict__.items():
                if key not in self.RESERVED and not key.startswith("_"):
                    event[key] = value
            if record.exc_info:
                event["exception"] = self.formatException(record.exc_info)
        event.setdefault("timestamp", datetime.now(UTC).isoformat())
        event.setdefault("level", record.levelname.lower())
        event.setdefault("logger", record.name)
        request_id = _request_id.get()
        if request_id is not None:
            event.setdefault("request_id", request_id)
        transport = _transport.get()
        if transport is not None:
            event.setdefault("transport", transport)
        return _redact(None, "", event)

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(self.event(record), default=str, separators=(",", ":"))


def _processors() -> list[Any]:
    # The stdlib handler does the one JSON serialization. structlog only enriches and redacts the
    # event dict,
    # then hands it to stdlib logging, which the JsonFormatter renders.
    return [
        structlog.contextvars.merge_contextvars,
        _add_request_id,
        _add_timestamp,
        structlog.processors.add_log_level,
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ]


def configure_logging(level: str = "INFO", stream: str = "stderr") -> None:
    """Route stdlib and structlog output to one JSON handler on ``stream`` (default stderr)."""
    numeric = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(numeric)
    handler: logging.Handler = logging.StreamHandler(
        sys.stdout if stream == "stdout" else sys.stderr
    )
    # structlog events reach this handler as stdlib records; JsonFormatter renders them as one JSON
    # line.
    handler.setFormatter(JsonFormatter())
    root.handlers = [handler]
    # httpx and httpcore log every upstream request URL at INFO. Those URLs carry submitted tool
    # input (e.g. ?q=WI-1001), which the gateway never logs, so only their warnings get through.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(max(numeric, logging.WARNING))

    structlog.configure(
        processors=_processors(),
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )


def uvicorn_log_config(level: str = "INFO") -> dict[str, Any]:
    """Uvicorn ``log_config`` sending every uvicorn logger through the gateway JSON formatter."""
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"json": {"()": f"{__name__}.JsonFormatter"}},
        "handlers": {
            "json": {
                "class": "logging.StreamHandler",
                "formatter": "json",
                "stream": "ext://sys.stderr",
            }
        },
        "loggers": {
            "uvicorn": {"handlers": ["json"], "level": level, "propagate": False},
            "uvicorn.error": {"handlers": ["json"], "level": level, "propagate": False},
            "uvicorn.access": {"handlers": ["json"], "level": level, "propagate": False},
        },
    }

"""Transport-independent invocation core shared by the REST and MCP adapters.

Every consumer, whatever the transport, goes through `GatewayService.invoke`. That keeps validation,
error mapping, execution, and audit behavior identical across protocols.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .audit import AuditSink
from .registry import ResourceNotFoundError, ToolRegistry
from .telemetry import InvocationTelemetry, current_trace_id

logger = logging.getLogger("shared_tool_gateway")


@dataclass(frozen=True, slots=True)
class InvocationOutcome:
    """Result of one invocation, independent of transport."""

    ok: bool
    invocation_id: str
    tool_name: str
    status: int
    code: str | None = None
    message: str | None = None
    data: Any = None
    duration_ms: float | None = None
    details: list[dict[str, Any]] = field(default_factory=list)


def validation_details(errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    # Pydantic's "input" key is deliberately dropped so submitted values are never echoed.
    return [
        {
            "field": ".".join(str(part) for part in error.get("loc", [])),
            "message": error.get("msg", "Invalid value"),
            "type": error.get("type", "validation_error"),
        }
        for error in errors
    ]


class GatewayService:
    """Runs a tool with the gateway contract: validate, execute, audit, and map errors."""

    def __init__(
        self,
        registry: ToolRegistry,
        sink: AuditSink,
        telemetry: InvocationTelemetry | None = None,
    ) -> None:
        self._registry = registry
        self._sink = sink
        self._telemetry = telemetry or InvocationTelemetry()

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    async def _record(self, event: dict[str, Any]) -> bool:
        # The sink may block on a database round trip, so it runs off the event loop.
        try:
            await run_in_threadpool(self._sink.record, event)
        except OSError as exc:
            # Log the exception type only; the path or payload could carry sensitive data.
            logger.error(
                "audit_write_failed",
                extra={"invocation_id": event["invocation_id"], "error_type": type(exc).__name__},
            )
            return False
        return True

    async def invoke(self, tool_name: str, raw_input: dict[str, Any]) -> InvocationOutcome:
        """Run one invocation inside a span, and record its outcome as a metric."""
        started = time.perf_counter()
        with self._telemetry.span(tool_name) as span:
            outcome = await self._invoke(tool_name, raw_input)
            # Attributes must be set while the span is open; set after it ends they are dropped.
            span.set_attribute("gateway.outcome", "success" if outcome.ok else "failure")
            if outcome.code:
                span.set_attribute("gateway.error.code", outcome.code)
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        self._telemetry.record(
            tool_name,
            "success" if outcome.ok else "failure",
            outcome.code,
            duration_ms,
        )
        return outcome

    async def _invoke(self, tool_name: str, raw_input: dict[str, Any]) -> InvocationOutcome:
        invocation_id = str(uuid4())
        started = time.perf_counter()

        def elapsed_ms() -> float:
            return round((time.perf_counter() - started) * 1000, 3)

        async def fail(
            code: str, message: str, status: int, details: list[dict[str, Any]] | None = None
        ) -> InvocationOutcome:
            # Fail closed: an invocation that cannot be audited is not answered.
            if not await self._record(
                _audit_event(
                    invocation_id, tool_name, "failure", elapsed_ms(), code, current_trace_id()
                )
            ):
                return _unrecorded(invocation_id, tool_name)
            return InvocationOutcome(
                ok=False,
                invocation_id=invocation_id,
                tool_name=tool_name,
                status=status,
                code=code,
                message=message,
                details=details or [],
            )

        tool = self._registry.get(tool_name)
        if tool is None:
            return await fail("TOOL_NOT_FOUND", f"Tool '{tool_name}' is not registered.", 404)

        try:
            validated = tool.input_model.model_validate(raw_input)
        except ValidationError as exc:
            return await fail(
                "INPUT_VALIDATION_FAILED",
                "Tool input did not match the published input schema.",
                422,
                details=validation_details(exc.errors()),
            )

        try:
            # Tools are synchronous; run them off the event loop so other requests
            # stay responsive (D7).
            result = await run_in_threadpool(tool.execute, validated)
        except ResourceNotFoundError as exc:
            return await fail("RESOURCE_NOT_FOUND", str(exc), 404)
        except Exception as exc:  # noqa: BLE001 - boundary: every tool failure becomes a 502 envelope
            # Only the exception type is logged; its message may contain sensitive values.
            logger.error(
                "tool_execution_failed",
                extra={
                    "invocation_id": invocation_id,
                    "tool_name": tool_name,
                    "error_type": type(exc).__name__,
                },
            )
            return await fail(
                "TOOL_EXECUTION_FAILED", "The tool could not complete the request.", 502
            )

        duration_ms = elapsed_ms()
        if not await self._record(
            _audit_event(invocation_id, tool_name, "success", duration_ms, None, current_trace_id())
        ):
            return _unrecorded(invocation_id, tool_name)
        return InvocationOutcome(
            ok=True,
            invocation_id=invocation_id,
            tool_name=tool_name,
            status=200,
            data=result,
            duration_ms=duration_ms,
        )


def _unrecorded(invocation_id: str, tool_name: str) -> InvocationOutcome:
    return InvocationOutcome(
        ok=False,
        invocation_id=invocation_id,
        tool_name=tool_name,
        status=503,
        code="AUDIT_UNAVAILABLE",
        message="The invocation could not be recorded, so the result was withheld.",
    )


def _audit_event(
    invocation_id: str,
    tool_name: str,
    outcome: str,
    duration_ms: float,
    error_code: str | None,
    trace_id: str | None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "event_type": "tool_invocation",
        "invocation_id": invocation_id,
        "trace_id": trace_id,
        "tool_name": tool_name,
        "outcome": outcome,
        "duration_ms": duration_ms,
    }
    if error_code:
        event["error_code"] = error_code
    return event

"""OpenTelemetry setup: spans and metrics for tool invocations.

The gateway calls the OpenTelemetry API unconditionally. Without a configured SDK provider
the API is a no-op, so telemetry costs nothing when disabled.

Exporters are chosen by ``OTEL_TRACES_EXPORTER`` and ``OTEL_METRICS_EXPORTER``:

- ``none`` (default): no export.
- ``console``: pretty JSON to stderr. Stdout is never used, because it carries the MCP
  stdio protocol.
- ``otlp``: OTLP over HTTP/protobuf. The endpoint and headers come from the standard
  ``OTEL_EXPORTER_OTLP_*`` variables read by the exporter itself.

Any other value is rejected at startup, so a typo does not silently disable telemetry.
"""

from __future__ import annotations

import os
import sys
from contextlib import AbstractContextManager

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    ConsoleMetricExporter,
    MetricExporter,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SpanExporter

SERVICE_NAME = "shared-engineering-tool-gateway"
INSTRUMENTATION = "shared_tool_gateway"
EXPORT_INTERVAL_MS = 10_000
_VALID_EXPORTERS = {"none", "console", "otlp"}

_tracer_provider: TracerProvider | None = None
_meter_provider: MeterProvider | None = None
_configured = False


def _exporter_mode(variable: str) -> str:
    mode = os.getenv(variable, "none").strip().lower()
    if mode not in _VALID_EXPORTERS:
        raise ValueError(f"{variable} must be one of none, console, otlp; got '{mode}'")
    return mode


def configure_telemetry() -> None:
    """Install SDK providers for the configured exporters. Safe to call more than once."""
    global _tracer_provider, _meter_provider, _configured
    if _configured:
        return
    traces = _exporter_mode("OTEL_TRACES_EXPORTER")
    metrics_mode = _exporter_mode("OTEL_METRICS_EXPORTER")
    resource = Resource.create({"service.name": SERVICE_NAME})

    if traces != "none":
        tracer_provider = TracerProvider(resource=resource)
        span_exporter: SpanExporter = (
            OTLPSpanExporter() if traces == "otlp" else ConsoleSpanExporter(out=sys.stderr)
        )
        tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
        trace.set_tracer_provider(tracer_provider)
        _tracer_provider = tracer_provider

    if metrics_mode != "none":
        metric_exporter: MetricExporter = (
            OTLPMetricExporter()
            if metrics_mode == "otlp"
            else ConsoleMetricExporter(out=sys.stderr)
        )
        reader = PeriodicExportingMetricReader(
            metric_exporter, export_interval_millis=EXPORT_INTERVAL_MS
        )
        meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
        metrics.set_meter_provider(meter_provider)
        _meter_provider = meter_provider

    _configured = True


def shutdown_telemetry() -> None:
    """Flush pending spans and metrics, then stop the exporters.

    Call once before the process exits.
    """
    global _tracer_provider, _meter_provider, _configured
    if _tracer_provider is not None:
        _tracer_provider.shutdown()
        _tracer_provider = None
    if _meter_provider is not None:
        _meter_provider.shutdown()
        _meter_provider = None
    _configured = False


class InvocationTelemetry:
    """Span and metric instruments for one tool invocation.

    Uses the global OpenTelemetry providers unless tracer and meter are injected
    (tests inject their own).
    """

    def __init__(
        self, tracer: trace.Tracer | None = None, meter: metrics.Meter | None = None
    ) -> None:
        self._tracer = tracer or trace.get_tracer(INSTRUMENTATION)
        meter = meter or metrics.get_meter(INSTRUMENTATION)
        # Metric and label names use Prometheus form (no dots) so PromQL backends can query them.
        # Span attributes keep OpenTelemetry dotted names; traces are not queried with PromQL.
        self._invocations = meter.create_counter(
            "gateway_tool_invocations_total",
            unit="1",
            description="Tool invocations by tool and outcome.",
        )
        self._duration = meter.create_histogram(
            "gateway_tool_duration_ms",
            unit="ms",
            description="Tool invocation duration in milliseconds.",
        )

    def span(self, tool_name: str) -> AbstractContextManager[trace.Span]:
        return self._tracer.start_as_current_span(
            "gateway.invoke", attributes={"gateway.tool.name": tool_name}
        )

    def record(
        self, tool_name: str, outcome: str, error_code: str | None, duration_ms: float
    ) -> None:
        attributes = {"tool_name": tool_name, "outcome": outcome}
        if error_code:
            attributes["error_code"] = error_code
        self._invocations.add(1, attributes)
        self._duration.record(duration_ms, attributes)


def current_trace_id() -> str | None:
    """Hex trace id of the active span, or None when tracing is not configured."""
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None

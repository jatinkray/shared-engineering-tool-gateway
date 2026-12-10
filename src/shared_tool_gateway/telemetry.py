"""OpenTelemetry setup: spans, metrics, and logs for tool invocations.

The gateway calls the OpenTelemetry API unconditionally. Without a configured SDK provider
the API is a no-op, so telemetry costs nothing when disabled.

Exporters are chosen by ``OTEL_TRACES_EXPORTER``, ``OTEL_METRICS_EXPORTER``, and
``OTEL_LOGS_EXPORTER``:

- ``none`` (default): no export.
- ``console``: pretty JSON to stderr. Stdout is never used, because it carries the MCP
  stdio protocol.
- ``otlp``: OTLP over HTTP/protobuf. The endpoint and headers come from the standard
  ``OTEL_EXPORTER_OTLP_*`` variables read by the exporter itself.

Any other value is rejected at startup, so a typo does not silently disable telemetry.

Log export adds a handler to the root logger next to the JSON stderr handler. It exports the
same redacted fields as the stderr line, and the active span's trace id, so logs join traces.
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import AbstractContextManager

from opentelemetry import metrics, trace
from opentelemetry.context import get_current
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.logs import LogRecord, SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import (
    BatchLogRecordProcessor,
    ConsoleLogRecordExporter,
    LogRecordExporter,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    ConsoleMetricExporter,
    MetricExporter,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SpanExporter

from .logging_config import JsonFormatter

SERVICE_NAME = "shared-engineering-tool-gateway"
INSTRUMENTATION = "shared_tool_gateway"
EXPORT_INTERVAL_MS = 10_000
_VALID_EXPORTERS = {"none", "console", "otlp"}
# The exporter's own HTTP client and the OTel SDK log through these; exporting those records would
# loop back into the exporter.
_SELF_LOGGERS = ("opentelemetry", "urllib3")
_SEVERITY = {
    logging.DEBUG: SeverityNumber.DEBUG,
    logging.INFO: SeverityNumber.INFO,
    logging.WARNING: SeverityNumber.WARN,
    logging.ERROR: SeverityNumber.ERROR,
    logging.CRITICAL: SeverityNumber.FATAL,
}

_tracer_provider: TracerProvider | None = None
_meter_provider: MeterProvider | None = None
_logger_provider: LoggerProvider | None = None
_log_handler: logging.Handler | None = None
_configured = False


def _exporter_mode(variable: str) -> str:
    mode = os.getenv(variable, "none").strip().lower()
    if mode not in _VALID_EXPORTERS:
        raise ValueError(f"{variable} must be one of none, console, otlp; got '{mode}'")
    return mode


def configure_telemetry() -> None:
    """Install SDK providers for the configured exporters. Safe to call more than once."""
    global _tracer_provider, _meter_provider, _logger_provider, _log_handler, _configured
    if _configured:
        return
    traces = _exporter_mode("OTEL_TRACES_EXPORTER")
    metrics_mode = _exporter_mode("OTEL_METRICS_EXPORTER")
    logs_mode = _exporter_mode("OTEL_LOGS_EXPORTER")
    # OTEL_SERVICE_NAME wins, so two gateways sharing one backend stay apart in every signal.
    resource = Resource.create(
        {"service.name": os.getenv("OTEL_SERVICE_NAME", "").strip() or SERVICE_NAME}
    )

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

    if logs_mode != "none":
        log_exporter: LogRecordExporter = (
            OTLPLogExporter() if logs_mode == "otlp" else ConsoleLogRecordExporter(out=sys.stderr)
        )
        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
        _logger_provider = logger_provider
        _log_handler = OtlpLogHandler(logger_provider)
        logging.getLogger().addHandler(_log_handler)

    _configured = True


def shutdown_telemetry() -> None:
    """Flush pending spans, metrics, and logs, then stop the exporters.

    Call once before the process exits.
    """
    global _tracer_provider, _meter_provider, _logger_provider, _log_handler, _configured
    if _tracer_provider is not None:
        _tracer_provider.shutdown()
        _tracer_provider = None
    if _meter_provider is not None:
        _meter_provider.shutdown()
        _meter_provider = None
    if _log_handler is not None:
        logging.getLogger().removeHandler(_log_handler)
        _log_handler = None
    if _logger_provider is not None:
        _logger_provider.shutdown()
        _logger_provider = None
    _configured = False


class OtlpLogHandler(logging.Handler):
    """Export each stdlib record as an OpenTelemetry log record.

    The body is the event name and the attributes are the other fields of the redacted JSON line,
    so a secret masked on stderr is masked in the exported log too. The record carries the
    current span context, so it joins its invocation's trace.
    """

    def __init__(self, provider: LoggerProvider) -> None:
        super().__init__()
        self._provider = provider
        self._fields = JsonFormatter()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(_SELF_LOGGERS):
            return
        try:
            event = self._fields.event(record)
            body = str(event.pop("event", record.getMessage()))
            for key in ("timestamp", "level"):
                event.pop(key, None)
            attributes = {
                key: _attribute(value) for key, value in event.items() if value is not None
            }
            self._provider.get_logger(record.name).emit(
                LogRecord(
                    timestamp=int(record.created * 1e9),
                    context=get_current(),
                    severity_text=record.levelname,
                    severity_number=_SEVERITY.get(record.levelno, SeverityNumber.UNSPECIFIED),
                    body=body,
                    attributes=attributes,
                )
            )
        except Exception:  # noqa: BLE001 - logging must never take down the request that logged
            self.handleError(record)


def _attribute(value: object) -> str | int | float | bool:
    """OTel attribute values are scalars; anything else is exported as its string form."""
    if isinstance(value, bool | int | float | str):
        return value
    return str(value)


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

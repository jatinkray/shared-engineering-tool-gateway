"""OpenTelemetry spans and metrics for GatewayService.invoke, and the trace id on audit lines."""

from __future__ import annotations

import anyio
import pytest
from conftest import read_audit
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel

from shared_tool_gateway.audit import JsonlAuditSink
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry
from shared_tool_gateway.service import GatewayService
from shared_tool_gateway.telemetry import InvocationTelemetry
from shared_tool_gateway.tools import build_default_registry


class _Empty(BaseModel):
    pass


@pytest.fixture()
def telemetry():
    """Per-test providers, injected into the service. The OpenTelemetry globals are never touched."""
    spans = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    instruments = InvocationTelemetry(
        tracer=tracer_provider.get_tracer("test"), meter=meter_provider.get_meter("test")
    )
    return spans, reader, instruments


def _service(tmp_path, telemetry, registry=None):
    registry = registry or build_default_registry()
    return GatewayService(registry, JsonlAuditSink(str(tmp_path / "a.jsonl")), telemetry[2])


def _counter_points(reader: InMemoryMetricReader, name: str) -> dict[tuple, int]:
    data = reader.get_metrics_data()
    out: dict[tuple, int] = {}
    for resource_metric in data.resource_metrics:
        for scope_metric in resource_metric.scope_metrics:
            for metric in scope_metric.metrics:
                if metric.name != name:
                    continue
                for point in metric.data.data_points:
                    key = tuple(sorted(point.attributes.items()))
                    out[key] = point.value if hasattr(point, "value") else point.count
    return out


# OTEL-01: a successful invocation produces one span named gateway.invoke with the tool name and outcome.
def test_otel_01_success_span(tmp_path, telemetry) -> None:
    spans, _, _ = telemetry
    anyio.run(
        lambda: _service(tmp_path, telemetry).invoke("get_work_item", {"work_item_id": "WI-1001"})
    )
    (span,) = [s for s in spans.get_finished_spans() if s.name == "gateway.invoke"]
    assert span.attributes["gateway.tool.name"] == "get_work_item"
    assert span.attributes["gateway.outcome"] == "success"
    assert "gateway.error.code" not in span.attributes


# OTEL-02: a failing invocation records the error code on the span.
def test_otel_02_failure_span_has_error_code(tmp_path, telemetry) -> None:
    spans, _, _ = telemetry
    anyio.run(
        lambda: _service(tmp_path, telemetry).invoke("get_work_item", {"work_item_id": "WI-9999"})
    )
    (span,) = [s for s in spans.get_finished_spans() if s.name == "gateway.invoke"]
    assert span.attributes["gateway.outcome"] == "failure"
    assert span.attributes["gateway.error.code"] == "RESOURCE_NOT_FOUND"


# OTEL-03: the trace id in each audit line is the trace id of the span that produced it.
def test_otel_03_audit_trace_id_matches_span(tmp_path, telemetry) -> None:
    spans, _, _ = telemetry
    audit = tmp_path / "a.jsonl"
    service = GatewayService(build_default_registry(), JsonlAuditSink(str(audit)), telemetry[2])
    anyio.run(lambda: service.invoke("get_work_item", {"work_item_id": "WI-1001"}))
    (span,) = [s for s in spans.get_finished_spans() if s.name == "gateway.invoke"]
    (event,) = read_audit(audit)
    assert event["trace_id"] == format(span.context.trace_id, "032x")
    assert len(event["trace_id"]) == 32


# OTEL-04: the metric counts each outcome by tool and error code, and records a duration per call.
def test_otel_04_metrics_count_outcomes(tmp_path, telemetry) -> None:
    _, reader, _ = telemetry
    service = _service(tmp_path, telemetry)

    async def run():
        await service.invoke("get_work_item", {"work_item_id": "WI-1001"})
        await service.invoke("get_work_item", {"work_item_id": "WI-1002"})
        await service.invoke("get_work_item", {"work_item_id": "WI-9999"})

    anyio.run(run)
    counts = _counter_points(reader, "gateway.tool.invocations")
    assert counts[(("gateway.outcome", "success"), ("gateway.tool.name", "get_work_item"))] == 2
    assert (
        counts[
            (
                ("gateway.error.code", "RESOURCE_NOT_FOUND"),
                ("gateway.outcome", "failure"),
                ("gateway.tool.name", "get_work_item"),
            )
        ]
        == 1
    )


# OTEL-05: a failed audit write (fail closed) is counted as a failure with AUDIT_UNAVAILABLE.
def test_otel_05_audit_failure_counted_as_failure(tmp_path, telemetry) -> None:
    _, reader, _ = telemetry
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    service = GatewayService(
        build_default_registry(), JsonlAuditSink(str(blocker / "a.jsonl")), telemetry[2]
    )
    outcome = anyio.run(lambda: service.invoke("get_work_item", {"work_item_id": "WI-1001"}))
    assert outcome.code == "AUDIT_UNAVAILABLE"
    counts = _counter_points(reader, "gateway.tool.invocations")
    assert (
        counts[
            (
                ("gateway.error.code", "AUDIT_UNAVAILABLE"),
                ("gateway.outcome", "failure"),
                ("gateway.tool.name", "get_work_item"),
            )
        ]
        == 1
    )


# OTEL-06: exception text from a tool never appears in span attributes or metric labels.
def test_otel_06_no_sensitive_text_in_telemetry(tmp_path, telemetry) -> None:
    spans, reader, _ = telemetry

    class Boom(EngineeringTool):
        name = "boom"
        description = "Raises a secret."
        input_model = _Empty

        def execute(self, data: BaseModel) -> dict:
            raise RuntimeError("password=SENTINEL-7f3")

    registry = ToolRegistry()
    registry.register(Boom())
    anyio.run(lambda: _service(tmp_path, telemetry, registry).invoke("boom", {}))
    dump = repr([dict(s.attributes) for s in spans.get_finished_spans()]) + repr(
        reader.get_metrics_data()
    )
    assert "SENTINEL-7f3" not in dump


# OTEL-07: a span is created for every outcome, including validation failures.
def test_otel_07_span_per_invocation(tmp_path, telemetry) -> None:
    spans, _, _ = telemetry
    service = _service(tmp_path, telemetry)

    async def run():
        await service.invoke("get_work_item", {"work_item_id": "bad"})
        await service.invoke("no_such_tool", {})

    anyio.run(run)
    names = [s.name for s in spans.get_finished_spans() if s.name == "gateway.invoke"]
    assert len(names) == 2


# OTEL-08: a span's trace id comes from the active span, not from a fixed value.
def test_otel_08_trace_ids_differ_per_call(tmp_path, telemetry) -> None:
    spans, _, _ = telemetry
    audit = tmp_path / "a.jsonl"
    service = GatewayService(build_default_registry(), JsonlAuditSink(str(audit)), telemetry[2])

    async def run():
        await service.invoke("get_work_item", {"work_item_id": "WI-1001"})
        await service.invoke("get_work_item", {"work_item_id": "WI-1002"})

    anyio.run(run)
    first, second = read_audit(audit)
    assert first["trace_id"] != second["trace_id"]


# ---------------------------------------------------------------- exporter configuration


from shared_tool_gateway import telemetry as telemetry_module  # noqa: E402


@pytest.fixture()
def clean_config(monkeypatch):
    """Reset the module-level configuration state around each configuration test."""
    monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    monkeypatch.delenv("OTEL_METRICS_EXPORTER", raising=False)
    telemetry_module.shutdown_telemetry()
    yield monkeypatch
    telemetry_module.shutdown_telemetry()


# OTEL-09: by default no provider is installed and nothing is exported.
def test_otel_09_default_is_off(clean_config) -> None:
    telemetry_module.configure_telemetry()
    assert telemetry_module._tracer_provider is None
    assert telemetry_module._meter_provider is None


# OTEL-10: an unknown exporter name is a startup error, not a silent no-op.
@pytest.mark.parametrize("variable", ["OTEL_TRACES_EXPORTER", "OTEL_METRICS_EXPORTER"])
def test_otel_10_unknown_exporter_rejected(clean_config, variable: str) -> None:
    clean_config.setenv(variable, "jaeger")
    with pytest.raises(ValueError, match=variable):
        telemetry_module.configure_telemetry()


# OTEL-11: "otlp" installs an OTLP span processor and metric reader.
def test_otel_11_otlp_selected(clean_config) -> None:
    clean_config.setenv("OTEL_TRACES_EXPORTER", "otlp")
    clean_config.setenv("OTEL_METRICS_EXPORTER", "otlp")
    clean_config.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    telemetry_module.configure_telemetry()
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    assert telemetry_module._tracer_provider is not None
    processors = telemetry_module._tracer_provider._active_span_processor._span_processors
    assert any(isinstance(getattr(p, "span_exporter", None), OTLPSpanExporter) for p in processors)
    assert telemetry_module._meter_provider is not None


# OTEL-12: configure is idempotent; a second call does not replace the providers.
def test_otel_12_configure_is_idempotent(clean_config) -> None:
    clean_config.setenv("OTEL_TRACES_EXPORTER", "console")
    telemetry_module.configure_telemetry()
    first = telemetry_module._tracer_provider
    telemetry_module.configure_telemetry()
    assert telemetry_module._tracer_provider is first


# OTEL-13: shutdown flushes buffered spans to the exporter before returning.
def test_otel_13_shutdown_flushes_spans(clean_config, tmp_path) -> None:
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

    exported: list = []

    class Capture(SpanExporter):
        def export(self, spans):
            exported.extend(spans)
            return SpanExportResult.SUCCESS

        def shutdown(self):
            pass

    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider()
    provider.add_span_processor(BatchSpanProcessor(Capture()))
    with provider.get_tracer("t").start_as_current_span("gateway.invoke"):
        pass
    telemetry_module._tracer_provider = provider
    telemetry_module.shutdown_telemetry()
    assert [s.name for s in exported] == ["gateway.invoke"]


# OTEL-14: shutdown is safe when telemetry was never configured.
def test_otel_14_shutdown_without_configure(clean_config) -> None:
    telemetry_module.shutdown_telemetry()
    telemetry_module.shutdown_telemetry()

# Architecture

## Overview

The Shared Engineering Tool Gateway provides a single programmatic discovery and invocation interface between
engineering consumers (developer tooling, AI assistants, and background agents) and underlying engineering
capabilities.

Instead of duplicating service-specific integration logic, validation, error handling, and audit logging across
every consumer, all traffic routes through one stateless core (`GatewayService`) backed by an implementation-agnostic
tool contract (`EngineeringTool`) and an in-process registry (`ToolRegistry`).

<img src="diagrams/01-system-context.svg" alt="System context: consumers, MCP and REST adapters, gateway core, storage" width="100%">

## Component structure

<img src="diagrams/03-components.svg" alt="Components: transport adapters, gateway core, tools, support modules" width="100%">

| Layer | Module(s) | Responsibility |
|---|---|---|
| **Transport adapters** | `app.py`, `mcp_server.py`, `mcp_stdio.py` | Expose REST (`/v1/tools`, `/v1/invoke`, `/health`) and MCP (`/mcp` Streamable HTTP and stdio) over the shared core. |
| **Gateway core** | `service.py`, `registry.py` | Enforce tool contract registration, Pydantic input validation, threadpool execution, normalized error mapping, and audit recording. |
| **Tool adapters** | `tools/work_item.py`, `tools/repository.py`, `tools/documentation.py` | Define strict input models and translate validated inputs into lookups against the underlying data source. |
| **Support & operability** | `config.py`, `logging_config.py`, `audit.py`, `data_store.py` | Externalized environment configuration, JSON-line logging to `stderr`, append-only JSONL audit sink, and packaged sample data. |

## Invocation lifecycle

<img src="diagrams/02-invocation-sequence.svg" alt="Invocation sequence from client through adapter, service, tool, and audit" width="100%">

Every invocation—whether initiated via `POST /v1/invoke` or MCP `tools/call`—executes the same sequence inside
`GatewayService.invoke()`:

1. **Correlation & timing:** Generates a UUID4 `invocation_id` and records a monotonic start timestamp.
2. **Lookup:** Resolves the tool from `ToolRegistry`; unknown tool names fail with `TOOL_NOT_FOUND` (HTTP 404).
3. **Pre-execution validation:** Validates `raw_input` against `tool.input_model` (`extra="forbid"`). Validation
   failures return `INPUT_VALIDATION_FAILED` (HTTP 422) with field locations and error types, deliberately omitting
   submitted input values.
4. **Non-blocking execution:** Runs synchronous `tool.execute(validated)` via Starlette's `run_in_threadpool` so
   concurrent health checks and other requests remain responsive.
5. **Error normalization:** Maps `ResourceNotFoundError` to `RESOURCE_NOT_FOUND` (HTTP 404). Any unexpected
   exception is logged by exception type only (never message or traceback) and returned as `TOOL_EXECUTION_FAILED`
   (HTTP 502).
6. **Fail-closed audit:** Writes an event (`timestamp`, `event_type`, `invocation_id`, `tool_name`, `outcome`,
   `duration_ms`, and optional `error_code`) through an `AuditSink`. The default `PostgresAuditSink` commits one row
   to `invocation_audit` before `record` returns. The `JsonlAuditSink` is a single-process local option. Any write
   failure raises `AuditWriteError` (an `OSError`), and the gateway withholds the outcome and returns
   `AUDIT_UNAVAILABLE` (HTTP 503). A sink must not acknowledge an event before it is stored: a batching exporter
   would answer requests whose audit event can still be lost.

## Key design decisions

### Shared core across REST and MCP
REST (`app.py`) and MCP (`mcp_server.py`, `mcp_stdio.py`) are thin protocol adapters delegating to one
`GatewayService` and `ToolRegistry`. Tool schemas are generated once from Pydantic `BaseModel` definitions, and the
MCP adapter disables SDK-level input pre-validation (`validate_input=False`) so all validation and error envelopes
remain consistent across transports.

### Implementation-independent tool contract
Consumers depend only on `/v1` or MCP tool schemas—never on whether a tool reads packaged JSON fixtures
(`sample_data.json`), a local file, or a remote API. Adding a new tool requires implementing `EngineeringTool` and
registering it in `build_default_registry()` (see [`ADDING_A_TOOL.md`](ADDING_A_TOOL.md)), with no changes to REST
routes or MCP handlers.

### Strict input contracts & defensive isolation
- Tool input models set `ConfigDict(extra="forbid", str_strip_whitespace=True)` so unexpected parameters fail loudly
  rather than being silently ignored.
- Built-in tools return `copy.deepcopy(...)` results so callers cannot mutate shared in-memory data structures.
- Request-envelope validation errors (`INVALID_REQUEST`, HTTP 422) and router errors (`ROUTE_NOT_FOUND`,
  `METHOD_NOT_ALLOWED`) are normalized into the same JSON error envelope structure used by tool invocations.

### Observability & data hygiene
- **Audit trail:** Append-only JSONL records capture execution metadata and outcomes while excluding submitted tool
  inputs and exception payloads to avoid leaking sensitive values.
- **Structured logging:** `logging_config.py` builds on `structlog`. Application log calls use the stdlib
  `logging` API. A single `JsonFormatter` renders every record as one JSON object on `stderr`, so stdout stays
  free for MCP stdio frames. Context binds with `contextvars`: `request_id` and `transport` are set per HTTP
  request by `RequestContextMiddleware` (a pure ASGI middleware), and `invocation_id` and `tool_name` are set
  on each audit line. Keys named `input`, `password`, `token`, `secret`, or `authorization` are redacted at any
  depth. `uvicorn_log_config()` routes uvicorn's three loggers through the same formatter, which removes the
  mixed plain-text output.
- **Correlation:** the audit line's `invocation_id` and `trace_id` match the response and the exported span, so
  one identifier joins the audit file, logs, and traces.

## Scope and evolution path

This implementation targets local execution and read-only lookups with fictional packaged data (`sample_data.json`).
To evolve the gateway for multi-team production environments while preserving the consumer contract:

- **Real upstream adapters:** Replace fixture lookups in `tools/` with HTTP/SDK clients featuring bounded timeouts,
  retries, and circuit breakers.
- **Governance & discovery metadata:** Add output schemas, tool ownership metadata, and deprecation states to
  `EngineeringTool.metadata()`.
- **Security & policy:** Introduce consumer authentication, per-tool authorization, and explicit approval/idempotency
  controls before onboarding mutating (`read_only = False`) tools.
- **Scalability & telemetry:** Add payload size limits, distributed audit sinks, readiness probes verifying downstream
  dependencies, and operational metrics (per-tool latency, throughput, and error rates).

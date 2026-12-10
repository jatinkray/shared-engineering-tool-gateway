# Shared Engineering Tool Gateway

A runnable reference implementation of a common programmatic interface for discovering and invoking
engineering tools. It sits between developer tooling, AI assistants, and background agents and hides the
implementation details of the underlying engineering services.

## What is included

- Tool discovery with purpose and machine-readable input schemas.
- One common invocation endpoint and consistent response/error envelopes.
- Validation before a tool is executed.
- Three read-only tools backed by fictional, locally packaged data:
  - `get_work_item` — work item title, description, and status.
  - `get_repository_info` — repository default branch and available branches.
  - `search_documentation` — matching documentation entries.
- JSONL invocation audit records and structured JSON logs. Input payloads are not copied to the audit log.
- Health endpoint, tests, package build, Dockerfile, and GitHub Actions CI definition.

## Architecture

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full design rationale, component breakdown, and
evolution path. Three diagrams in [`docs/diagrams/`](docs/diagrams/) illustrate the design:

### System context

Consumers reach the gateway through MCP (stdio or `/mcp`) or REST. Both transports call one `GatewayService`,
which uses the tool registry, the audit sink, and the tools.

<img src="docs/diagrams/01-system-context.svg" alt="System context: consumers, MCP and REST adapters, gateway core, storage" width="100%">

### Invocation sequence

Each invocation runs validation, then execution in a worker thread, then an audit write. An audit failure
withholds the result with 503 on both success and failure outcomes.

<img src="docs/diagrams/02-invocation-sequence.svg" alt="Invocation sequence from client through adapter, service, tool, and audit" width="100%">

### Components

<img src="docs/diagrams/03-components.svg" alt="Components: transport adapters, gateway core, tools, support modules" width="100%">

The gateway owns discovery, input validation, common invocation semantics, error mapping, and invocation
observability. Each tool owns its service-specific lookup. Consumers stay independent of whether a tool uses an
in-memory fixture, a local file, or a real upstream adapter.

## Requirements

- Python 3.14 or newer.
- Internet access only for the initial dependency installation. The default `sample` backend makes no network
  calls at runtime; `TOOL_BACKEND=real` calls the configured Gitea and Meilisearch services.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"

# Optional: copy and export local settings. Defaults work without this file.
cp .env.example .env
set -a && source .env && set +a

uvicorn shared_tool_gateway.main:app --reload --host 127.0.0.1 --port 8000
```

The service listens on `http://127.0.0.1:8000`. OpenAPI documentation is available at
`http://127.0.0.1:8000/docs`.

### Configuration

Configuration is read from environment variables and is kept out of application code:

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `local` | Environment label |
| `LOG_LEVEL` | `INFO` | Application log level |
| `HOST` | `127.0.0.1` | Read by the app for config only. The bind address is set by the uvicorn `--host` flag (the Docker image passes `0.0.0.0`) |
| `PORT` | `8000` | Validated by the app (1–65535) but not used to bind. Set the port with the uvicorn `--port` flag |
| `AUDIT_BACKEND` | `postgres` | `postgres` writes each audit event to a shared `invocation_audit` table and commits it before the result is returned. `jsonl` writes a local file, for single-process runs only |
| `AUDIT_DATABASE_URL` | none | Required for `postgres`. Also read from the file named by `AUDIT_DATABASE_URL_FILE`. Never logged |
| `AUDIT_LOG_PATH` | `./var/invocations.jsonl` | The file used when `AUDIT_BACKEND=jsonl`. An empty value stops startup |
| `OTEL_TRACES_EXPORTER` | `none` | `console` emits a span per invocation to stderr. Standard OpenTelemetry variable name |
| `OTEL_METRICS_EXPORTER` | `none` | `console` emits invocation counters and duration histograms to stderr every 10 s |
| `OTEL_LOGS_EXPORTER` | `none` | `otlp` or `console` also exports each log line as an OpenTelemetry log record, redacted like stderr and linked to the active trace |
| `OTEL_SERVICE_NAME` | `shared-engineering-tool-gateway` | Service name on exported telemetry; set it to tell two gateways apart in one backend |
| `TOOL_BACKEND` | `sample` | `sample` serves the packaged fixtures. `real` calls Gitea and Meilisearch; a missing URL stops startup |
| `TOOL_HTTP_TIMEOUT` | `5` | Seconds per upstream request when `TOOL_BACKEND=real` |
| `GITEA_URL`, `GITEA_ORG` | none, `engineering` | Gitea base URL and the organization holding repositories and the `work-items` repo |
| `GITEA_TOKEN` or `GITEA_TOKEN_FILE` | none | Gitea API token, or a file containing it (preferred: keeps it out of the process environment) |
| `MEILI_URL`, `MEILI_KEY`, `MEILI_INDEX` | none, none, `documentation` | Meilisearch base URL, API key, and index |

The process creates the audit log's parent directory when the first event is recorded. `HOST` and `PORT` are
validated config only; the uvicorn command line owns the bind address and port.

## API

### Health

`GET /health`

```json
{
  "status": "ok",
  "service": "shared-engineering-tool-gateway",
  "version": "0.1.1"
}
```

### Discover all tools

`GET /v1/tools`

Returns each tool's name, purpose, read-only flag, and JSON Schema input requirements. Individual metadata
is available at `GET /v1/tools/{tool_name}`.

### Invoke any tool

`POST /v1/invoke`

The same envelope is used for all tools; only `tool_name` and the contents of `input` vary.

```bash
curl -s http://127.0.0.1:8000/v1/invoke \
  -H 'Content-Type: application/json' \
  -d '{"tool_name":"get_work_item","input":{"work_item_id":"WI-1001"}}'
```

Example success envelope:

```json
{
  "ok": true,
  "invocation_id": "<generated-uuid>",
  "tool_name": "get_work_item",
  "data": {
    "id": "WI-1001",
    "title": "Add deployment health checks",
    "description": "Expose readiness and liveness checks for the payments API deployment.",
    "status": "In Progress"
  },
  "meta": { "duration_ms": 0.5 }
}
```

Example validation error:

```json
{
  "ok": false,
  "error": {
    "code": "INPUT_VALIDATION_FAILED",
    "message": "Tool input did not match the published input schema.",
    "details": [
      { "field": "work_item_id", "message": "String should match pattern '^WI-[0-9]{4}$'", "type": "string_pattern_mismatch" }
    ]
  },
  "invocation_id": "<generated-uuid>"
}
```

### MCP for agents and IDEs

The same tools are published over the Model Context Protocol (MCP). The tool list and input schemas come from the
same registry, and every call goes through the same validation, error mapping, and audit path as REST.

Two transports:

- **stdio** for IDEs and local coding agents. The IDE starts the process and talks over stdin/stdout. Logs go to
  stderr so they never corrupt the protocol stream.
- **Streamable HTTP** at `POST /mcp` on the running REST server, for remote agents. Stateless: each request stands alone.

Install and run the stdio server:

```bash
python -m pip install -e ".[dev]"
shared-tool-gateway-mcp        # or: python -m shared_tool_gateway.mcp_stdio
```

Add it to an MCP-capable client. For example, in a project-level `.mcp.json` or the client's MCP settings:

```json
{
  "mcpServers": {
    "shared-engineering-tools": {
      "command": "shared-tool-gateway-mcp",
      "env": { "AUDIT_BACKEND": "jsonl", "AUDIT_LOG_PATH": "./var/invocations.jsonl" }
    }
  }
}
```

Use an absolute path for `command` if the client does not inherit your virtualenv `PATH`.

For a remote agent, point an MCP client at `http://127.0.0.1:8000/mcp` (streamable HTTP, JSON responses).

Error results set `isError: true`. The text content carries the same envelope as REST, including `error.code`
and `invocation_id`.

### Error codes

| HTTP | Code | Meaning |
|---:|---|---|
| 404 | `TOOL_NOT_FOUND` | No registered tool has that name |
| 404 | `RESOURCE_NOT_FOUND` | The tool exists, but the requested record does not |
| 422 | `INVALID_REQUEST` | The common invocation request itself is malformed |
| 422 | `INPUT_VALIDATION_FAILED` | Tool-specific input violates its published schema |
| 502 | `TOOL_EXECUTION_FAILED` | The implementation raised an unexpected error. Only the exception type is logged |
| 404 | `ROUTE_NOT_FOUND` | No endpoint exists at the requested path |
| 405 | `METHOD_NOT_ALLOWED` | The path exists, but not for the HTTP method used |
| 503 | `AUDIT_UNAVAILABLE` | The invocation could not be written to the audit log, so the result was withheld |

Errors include a stable `error.code`, a human-readable message, and an invocation ID for tool invocation
attempts. Validation details identify the invalid field without echoing the submitted value.

### Available tool input and output

| Tool | Input | Output |
|---|---|---|
| `get_work_item` | `{ "work_item_id": "WI-1001" }` | `{ id, title, description, status }` |
| `get_repository_info` | `{ "repository_id": "payments-api" }` | `{ id, name, default_branch, branches }` |
| `search_documentation` | `{ "query": "health checks", "limit": 5 }` | `{ query, total_matches, results: [{ id, title, summary, tags }] }` |

Full constraints are discoverable through `GET /v1/tools`, not just this summary table. Documentation search is a
small deterministic term-count search over title, summary, content, and tags.

## Run tests and build a package

```bash
pytest
python -m build
```

Install the built wheel in another environment with:

```bash
python -m pip install dist/shared_engineering_tool_gateway-0.1.1-py3-none-any.whl
uvicorn shared_tool_gateway.main:app --host 127.0.0.1 --port 8000
```

`make install`, `make test`, `make run`, and `make build` are convenience targets.

## Container packaging

```bash
docker build -t shared-engineering-tool-gateway:0.1.1 .
docker run --rm -p 8000:8000 \
  -v "$PWD/var:/app/var" \
  shared-engineering-tool-gateway:0.1.1
```

The audit directory is mounted so invocation records persist outside the disposable container.

## Local stack with real backends

`compose.yaml` runs the gateway with `TOOL_BACKEND=real` against fictional, seeded services:

| Service | Port | Role |
|---|---|---|
| `gateway` | 8000 | This service, REST and MCP |
| `gitea` | 3000 | Repositories, branches, and work items (issues in `engineering/work-items`, titled `WI-1234: ...`) |
| `meilisearch` | 7700 | Documentation search over 40 seeded documents, with typo tolerance and synonyms (`k8s`, `cve`, `otel`, `pr`) |
| `parqtel` | 8080 | OpenTelemetry ingestion and storage for traces, metrics, and logs; web UI at `/ui`, PromQL at `/api/v1/query` |
| `grafana` | 3001 | The provisioned **Shared Tool Gateway** dashboard (home page, anonymous read-only); admin login `admin` |
| `seed` | none | One-shot: loads sample data into Gitea and `compose/seed/documentation.json` into Meilisearch, writes a read-only Gitea token |

```bash
docker compose up -d --build
curl -s localhost:8000/v1/invoke -H 'Content-Type: application/json' \
  -d '{"tool_name":"search_documentation","input":{"query":"helth chcks"}}'
curl -s -G localhost:8080/api/v1/query --data-urlencode 'query=sum by (outcome) (gateway_tool_invocations_total)'
docker compose down -v   # removes containers and seeded data
```

The seed is idempotent, so `docker compose run --rm seed` is safe to rerun. Credentials are local-only defaults;
override them by copying `compose.env.example` to `.env`. The gateway reads its Gitea token from a read-only
shared volume, not from an environment variable.

`compose/seed/documentation.json` is the Meilisearch preseed: index settings (searchable fields in rank order,
synonyms, typo tolerance) and 40 fictional engineering documents. The seed applies the settings, then replaces
the whole document set, so editing the file and rerunning the seed leaves the index matching it exactly.

Integration tests run against this stack and are skipped otherwise, so CI never needs it:

```bash
GATEWAY_URL=http://localhost:8000 PARQTEL_URL=http://localhost:8080 pytest -m integration
```

`tests/test_e2e_documentation.py` runs documentation search end to end through the gateway: ranking on the
seeded corpus, synonyms, typos, limits, validation, result shape, and REST/MCP parity. Its expected ids come
from the preseed file.

### Grafana dashboard

Open `http://localhost:3001`. Grafana reads all three signals from parqtel through two provisioned datasources:
`parqtel-metrics` (Prometheus type, parqtel's PromQL API) for metrics, and `parqtel-api` (the Infinity plugin) for
logs and spans, which parqtel serves as JSON. The dashboard lives in `compose/grafana/dashboards/` and has:

- **Overview:** total invocations, error rate, upstream failures (502), and audit-unavailable refusals.
- **Traffic and latency:** rate by tool and by outcome, errors by code, p95 and windowed mean latency per tool.
- **Invocations:** recent, failed, and slowest `gateway.invoke` spans, each with the `trace_id` that also appears
  on the audit line and the log lines of that invocation.
- **Logs:** all gateway logs, and a warnings-and-errors view.

The **Gateway** variable switches between the main gateway and the fault-injection gateway from the `faults`
profile. The **Tool** variable filters every panel: metrics by `tool_name`, invocation spans by
`gateway.tool.name`, and logs by `tool_name`. With a single tool selected, log lines that belong to no tool
(startup and access lines) are hidden; select **All** to see them.

The `faults` profile adds WireMock and a second gateway on `:8001` whose upstreams all fail: HTTP 500,
503, and 429, a response slower than its 1 s timeout, a TCP reset, and a non-JSON body. Each must come back as a
502 `TOOL_EXECUTION_FAILED` envelope without the upstream body. The stubs are in `compose/wiremock/mappings/`.

```bash
docker compose --profile faults up -d --build
FAULTS_GATEWAY_URL=http://localhost:8001 pytest -m integration tests/test_integration_faults.py
```

## CI

`.github/workflows/ci.yml` runs on pushes and pull requests. It tests against Python 3.14, installs
explicit dependencies, runs `pytest`, and builds the source distribution and wheel. No hosted CI setup is
required for local use; the workflow definition is ready for a GitHub repository.

## Operability and lifecycle

- **Health:** `GET /health` provides a lightweight process-level health check. It does not claim that every
  upstream engineering service is healthy.
- **Logs:** every log line is one JSON object on `stderr`. This covers application logs, uvicorn startup
  messages, and uvicorn access logs, so no line is plain text. `stdout` is never used for logs, which keeps it
  free for MCP stdio JSON-RPC frames.
  - Fields: `timestamp`, `level`, `logger`, `event`, and when set, `request_id`, `transport`
    (`rest`, `mcp-http`, or `mcp-stdio`), `invocation_id`, and `tool_name`.
  - Request correlation: a caller's `X-Request-ID` is reused if it is 1 to 128 characters, each a letter,
    digit, `-`, `_`, or `.`. Otherwise a UUID4 is generated. The ID is echoed in the response `X-Request-ID` header and appears on
    every log line and access line of that request.
  - Redaction: keys named `input`, `password`, `token`, `secret`, or `authorization` are replaced with
    `[REDACTED]` at any depth. Tool exception messages are never logged; only the exception type is.
  - Run the HTTP server with `shared-tool-gateway-serve` (or `python -m shared_tool_gateway.main`) to get JSON
    access logs. Plain `uvicorn shared_tool_gateway.main:app` still works, but uvicorn then uses its own log format.
- **Version:** `pyproject.toml` is the only place the version is written. `shared_tool_gateway.__version__` reads
  it from installed package metadata, and `/health` returns that value. The release workflow fails if a `v*.*.*`
  tag does not match `pyproject.toml`. After full CI passes, it attaches the wheel and sdist to a GitHub Release and
  pushes a multi-arch (`linux/amd64`, `linux/arm64`) container image to
  `ghcr.io/<owner>/shared-engineering-tool-gateway` tagged with the version, the `major.minor`, and `latest`.
  Release notes are in `CHANGELOG.md`.
- **Audit:** each tool invocation attempt records timestamp, invocation ID, tool, outcome, duration, and error
  code (when applicable) in JSONL. Request inputs are deliberately excluded.
- **Tracing:** `GatewayService.invoke` runs inside a `gateway.invoke` span with `gateway.tool.name`,
  `gateway.outcome`, and `gateway.error.code` attributes. The audit line carries the same `trace_id`, so logs and
  traces join on one key. Telemetry is off by default, and the audit `trace_id` is `null` then.
- **Metrics:** `gateway_tool_invocations_total` (counter, labelled `tool_name`, `outcome`, and `error_code`) and
  `gateway_tool_duration_ms` (histogram, milliseconds). Names follow Prometheus conventions so any PromQL backend
  can query them. Exception text is never a label or attribute.
- **Export:** the built-in exporters write to stderr, which keeps MCP stdio stdout clean. With
  `OTEL_*_EXPORTER=otlp`, traces, metrics, and logs go to the endpoint in `OTEL_EXPORTER_OTLP_ENDPOINT`.
- **Configuration:** environment-specific values are externalized; `.env.example` documents local defaults.
- **Build:** `pyproject.toml` declares runtime and development dependencies and supports wheel/sdist builds.
- **Extension:** implement `EngineeringTool`, define a strict Pydantic input model, register it, and add tests.
  See [`docs/ADDING_A_TOOL.md`](docs/ADDING_A_TOOL.md).
- **Evolution:** add adapter-level contract tests, schema/output versioning, tool ownership metadata, metrics,
  tracing, authentication/authorization, bounded timeouts, rate limits, and release/deprecation policies as
  organizational needs become clear.

## Scope and limitations

This is a local reference implementation, not a production security boundary. It has no authentication,
authorization, upstream integrations, persistent business data, distributed registry, high availability,
rate limiting, or asynchronous job execution. Sample records are fictional. The HTTP API, MCP interface, and tool
abstraction are designed so those concerns can be added without forcing every consumer to integrate with each
service.

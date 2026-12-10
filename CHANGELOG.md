# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Commit messages should use
[Conventional Commits](https://www.conventionalcommits.org/) so entries can be grouped by type.

## [Unreleased]

### Changed
- **Breaking:** the audit sink defaults to Postgres (`AUDIT_BACKEND=postgres`, `AUDIT_DATABASE_URL` required). Each
  event is committed before the result is returned, so audit is shared across replicas and fails closed. Set
  `AUDIT_BACKEND=jsonl` for the previous local-file behavior.
- Compose runs an `audit-db` Postgres service that both gateways write to, replacing the per-container JSONL volume.

### Changed
- **Breaking:** metrics are renamed to Prometheus form so PromQL backends can query them.
  `gateway.tool.invocations` is now `gateway_tool_invocations_total`, `gateway.tool.duration` is now
  `gateway_tool_duration_ms`, and the labels are `tool_name`, `outcome`, and `error_code`. Span attributes are
  unchanged.

### Added
- `TOOL_BACKEND=real` serves the same three tools from Gitea (work items, repositories) and Meilisearch
  (documentation search), with the same names and input schemas as the sample backend.
- `compose.yaml` runs the gateway on seeded Gitea and Meilisearch, with telemetry ingested by parqtel.
- Opt-in integration tests against the compose stack (`pytest -m integration`).
- A Meilisearch preseed (`compose/seed/documentation.json`): 40 fictional documents with ranked searchable
  fields, synonyms, and typo tolerance, plus end-to-end documentation search tests against it.
- A `faults` compose profile with WireMock stubs for upstream 5xx, 429, timeouts, connection resets, and
  non-JSON bodies, and integration tests asserting each becomes a 502 envelope.
- `OTEL_LOGS_EXPORTER` exports log lines as OpenTelemetry log records, redacted like stderr and carrying the
  trace id. `OTEL_SERVICE_NAME` overrides the exported service name.
- Grafana in the compose stack, with a provisioned Shared Tool Gateway dashboard over metrics, traces, and logs
  from parqtel.

### Fixed
- The httpx and httpcore loggers no longer log upstream request URLs at INFO. Those URLs carried submitted tool
  input (for example `?q=WI-1001`), which the gateway otherwise never logs.

## [0.1.1]

### Added
- Structured logging, release versioning, and CI gates (ruff, mypy strict, coverage at 90%).
- `__version__` is read from installed package metadata; `pyproject.toml` is the single version source.
- Tagged releases publish a multi-arch (amd64 and arm64) container image to GHCR alongside the GitHub Release
  artifacts.

## [0.1.0]

### Added
- REST discovery and invocation API with a common error envelope and JSONL audit trail.
- Three read-only tools: `get_work_item`, `get_repository_info`, `search_documentation`.
- MCP adapter over stdio (`shared-tool-gateway-mcp`) and streamable HTTP at `/mcp`.
- OpenTelemetry spans and metrics per invocation, with console and OTLP exporters, and a trace id on each audit line.
- Multi-stage container image running as a non-root user.

# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Commit messages should use
[Conventional Commits](https://www.conventionalcommits.org/) so entries can be grouped by type.

## [Unreleased]

### Changed
- **Breaking:** metrics are renamed to Prometheus form so PromQL backends can query them.
  `gateway.tool.invocations` is now `gateway_tool_invocations_total`, `gateway.tool.duration` is now
  `gateway_tool_duration_ms`, and the labels are `tool_name`, `outcome`, and `error_code`. Span attributes are
  unchanged.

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

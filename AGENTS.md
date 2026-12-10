# AGENTS.md

Guidance for AI coding agents working in this repository.

## Overview

Shared engineering tool gateway exposing one discovery and invocation contract over REST (`/v1/tools`,
`/v1/tools/{name}`, `/v1/invoke`, `/health`), Streamable HTTP MCP (`/mcp`), and stdio MCP. Tools are read-only
and backed by fictional data in `src/shared_tool_gateway/data/sample_data.json`. No auth, by design. Python
`>=3.14` only.

## Read on demand

Do not pre-read unrelated docs. Read only what matches your task:

| Task | Read first |
|---|---|
| Endpoints, error codes, response envelopes | [README.md](README.md) (sections below are parsed by tests) |
| Architecture, invocation flow, logging/OTel | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) (skip `docs/diagrams/*.svg` unless editing diagrams) |
| Adding or modifying a tool | [docs/ADDING_A_TOOL.md](docs/ADDING_A_TOOL.md) |
| Dependencies, linting, typing, coverage | [pyproject.toml](pyproject.toml) |
| CI, release, container, CVE exceptions | [.github/workflows/ci.yml](.github/workflows/ci.yml), [Dockerfile](Dockerfile), [.hadolint.yaml](.hadolint.yaml), [.trivyignore](.trivyignore) |

## Code map

```text
src/shared_tool_gateway/
  app.py            FastAPI factory, REST routes, error envelopes, /mcp mount
  service.py        GatewayService: shared invoke pipeline (REST, MCP HTTP, stdio)
  registry.py       EngineeringTool ABC and ToolRegistry (snake_case, duplicate check)
  tools/            one module per tool; tools/__init__.py builds default registry
  mcp_server.py     MCP tool/resource adapter
  mcp_stdio.py      stdio MCP entrypoint (shared-tool-gateway-mcp)
  main.py           `app` for uvicorn; serve() for shared-tool-gateway-serve
  config.py         frozen Settings from env vars
  logging_config.py structlog JSON logging, contextvars, redaction, uvicorn log routing
  telemetry.py      OpenTelemetry spans and metrics; optional OTLP export
  audit.py          append-only JSONL audit sink (metadata only)
  data_store.py     loads sample_data.json via importlib.resources
tests/              pytest; conftest.py builds test app with tmp_path audit sink;
                    key suites: test_contract_schemathesis.py, test_logging_structure.py,
                    test_telemetry.py, test_audit_security_config.py,
                    test_discovery_and_envelope.py, test_tools_registry_ops.py,
                    test_plan_gaps.py, test_wheel_smoke.py (`slow` marker)
```

Root files: `pyproject.toml`, `CHANGELOG.md`, `MANIFEST.in`, `setup.cfg`, `Dockerfile`, `.hadolint.yaml`,
`.trivyignore`, `Makefile`, `.github/workflows/{ci.yml,release.yml}`.

## Commands

Run from repo root (prefix with `.venv/bin/` if virtualenv is not activated; note `make test` runs bare
`pytest` without coverage):

```bash
python -m pip install -e ".[dev]"                                              # initial setup (Python 3.14)
pytest -m "not slow"                                                           # fast inner loop (skips wheel-install smoke tests)
ruff format --check . && ruff check . && mypy                                  # lint, format, strict type check
pytest --cov=shared_tool_gateway --cov-report=term-missing --cov-fail-under=90 # full suite + 90% branch coverage gate
python -m build                                                                # wheel + sdist into dist/
hadolint Dockerfile                                                            # container lint
```

A change is not complete until `ruff format --check .`, `ruff check .`, `mypy`, and the `pytest --cov...`
command all pass locally.

## Hard invariants

Do not bypass these or "fix" failing assertions by weakening tests:

1. **Single invoke pipeline:** REST, `/mcp`, and stdio must all call `GatewayService.invoke`. Never add
   transport-specific business logic.
2. **Stdio stream isolation:** `mcp_stdio.py` must log only to `stderr`. Anything written to `stdout` corrupts
   the MCP JSON-RPC stream.
3. **Data hygiene & fail-closed audit:** Never log or audit submitted input values or exception messages
   (`tests/test_audit_security_config.py`, `tests/test_logging_structure.py`). Logging redacts `input`,
   `password`, `token`, `secret`, and `authorization` keys. Discovery and `INVALID_REQUEST` envelope rejections
   are not audited (`test_aud_05`, `test_aud_06`).
4. **Fixed error & README contracts:** Errors use the `error` envelope with documented codes and no `meta`
   (`test_err_13`); success responses include `meta`. Never return unhandled 500s (`test_contract_schemathesis.py`).
   Keep `curl -s ... -d '...'`, `Example success envelope:`, `### Health`, and `### Error codes` in
   [README.md](README.md) in their current shape (`test_mnt_01`, `test_pkg_04`, `test_err_12`).
5. **Tool contract:** Tool names are case-sensitive and untrimmed (`test_inv_08`, `test_inv_09`); every built-in
   tool sets `read_only = True` (`test_reg_09`).
6. **Python floor & single version source:** `requires-python = ">=3.14"` (no older-Python shims). `__version__`
   reads package metadata; `pyproject.toml`, `CHANGELOG.md`, and `README.md` `### Health` version must match
   (`test_pkg_04`). `ruff` stays declared in `dev` and gated in CI (`test_pkg_09`).
7. **Repo hygiene:** Never use the em-dash character (U+2014) in committed files. Every relative markdown link
   in `AGENTS.md` and `docs/` must resolve. Never commit `temp/`, `dist/`, `var/`, or `.env`.

## Working rules

- **Adding a tool:** Follow [docs/ADDING_A_TOOL.md](docs/ADDING_A_TOOL.md) (strict Pydantic `ConfigDict(extra="forbid")`,
  `EngineeringTool` subclass, register in `tools/__init__.py`, add success/invalid-input/not-found/failure tests,
  document new output fields in `README.md`). REST and MCP surfaces need no edits.
- **Changes & config:** Follow existing patterns; externalize config via `config.py` env vars; keep sample data
  fictional (no real integrations or secrets); pin any new dependencies with bounds in `pyproject.toml`. Keep
  `AGENTS.md` and `docs/ARCHITECTURE.md` in sync with code changes.
- **Logging & telemetry:** Logs are JSON lines on `stderr` with `request_id` (from `X-Request-ID` or generated,
  echoed in response headers), `invocation_id`, `tool_name`, and `transport`. `GatewayService.invoke` emits
  OTel spans/metrics and writes `trace_id` to audit events; OTLP export stays optional via env vars.
- **Tests:** Tests must catch plausible consumer-visible bugs (no tautologies, source-text checks, or echo
  tests), stay deterministic/order-independent, and use `tmp_path` for audit files. Run `ruff format .` before
  final checks; pass `mypy` with no new `# type: ignore`.
- **Containers & CI:** Keep `Dockerfile` multi-stage on `python:3.14-slim`, UID `10001`, with stdlib
  `HEALTHCHECK`. Do not add entries to `.trivyignore` without a stated reason and removal condition, and do not
  add CI push/publish steps or secrets without maintainer approval.

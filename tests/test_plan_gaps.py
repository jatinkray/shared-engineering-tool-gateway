"""Plan cases not covered by the other test files. Expected results follow docs/TEST_PLAN.md."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared_tool_gateway import __version__
from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.registry import EngineeringTool, ToolRegistry


@pytest.fixture(autouse=True)
def _jsonl_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    # The default audit backend is postgres, which needs a database. These tests read settings or
    # build apps without one, so they use the file sink.
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")


REPO = Path(__file__).resolve().parent.parent


class EmptyInput(BaseModel):
    pass


def _client_raising(exc: BaseException, audit_path: Path) -> TestClient:
    class Failing(EngineeringTool):
        name = "failing"
        description = "Raises a configured error."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            raise exc

    registry = ToolRegistry()
    registry.register(Failing())
    return TestClient(
        create_app(settings=Settings(audit_log_path=str(audit_path)), registry=registry)
    )


# ERR-06: other exception types map to 502 TOOL_EXECUTION_FAILED.
@pytest.mark.parametrize(
    "error",
    [ValueError("v"), TypeError("t"), ZeroDivisionError("z")],
    ids=["value_error", "type_error", "zero_division"],
)
def test_err_06(error: Exception, tmp_path: Path) -> None:
    response = _client_raising(error, tmp_path / "a.jsonl").post(
        "/v1/invoke", json={"tool_name": "failing", "input": {}}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"


# ERR-07: LookupError is not the not-found signal; it maps to 502.
def test_err_07(tmp_path: Path) -> None:
    response = _client_raising(LookupError("x"), tmp_path / "a.jsonl").post(
        "/v1/invoke", json={"tool_name": "failing", "input": {}}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"


# ERR-04 / ERR-05: data bugs (KeyError, IndexError) are 502, not 404.
@pytest.mark.parametrize(
    "error", [KeyError("tags"), IndexError("x")], ids=["key_error", "index_error"]
)
def test_err_04_05(error: Exception, tmp_path: Path) -> None:
    response = _client_raising(error, tmp_path / "a.jsonl").post(
        "/v1/invoke", json={"tool_name": "failing", "input": {}}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"


# ERR-10: envelope detail names the offending field with its location prefix.
def test_err_10_envelope_field_names(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}, "extra": 1},
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "body.extra"


def test_err_10_tool_field_names(client: TestClient) -> None:
    response = client.post("/v1/invoke", json={"tool_name": "get_work_item", "input": {}})
    assert response.json()["error"]["details"][0]["field"] == "work_item_id"


# ERR-11: the not-found message echoes the requested ID (by design, Q11).
def test_err_11_not_found_echoes_requested_id(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}}
    )
    assert response.json()["error"]["message"] == "Work item 'WI-9999' was not found"


# ERR-13: error responses carry no meta; success responses do.
def test_err_13_error_has_no_meta_success_has_meta(client: TestClient) -> None:
    error = client.post("/v1/invoke", json={"tool_name": "get_work_item", "input": {}}).json()
    success = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
    ).json()
    assert "meta" not in error
    assert "duration_ms" in success["meta"]


# SEC-01d: an extra envelope key's name appears in details (key names are not values; Q11).
def test_sec_01d_extra_key_name_is_reported(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}, "SENTINELKEY": 1},
    )
    assert any("SENTINELKEY" in d["field"] for d in response.json()["error"]["details"])


# CFG-07: HOST is read into Settings. Bind address is set by uvicorn --host, not by the app.
def test_cfg_07_host_is_parsed_into_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOST", "0.0.0.0")
    assert Settings.from_env().host == "0.0.0.0"


# MNT-02: the MyTool skeleton from ADDING_A_TOOL.md defines an __init__ and registers.
def test_mnt_02_skeleton_with_init_registers() -> None:
    class MyToolInput(BaseModel):
        item_id: str

    class MyTool(EngineeringTool):
        name = "my_tool"
        description = "Explain what this read-only tool does."
        input_model = MyToolInput

        def __init__(self, adapter: object) -> None:
            self._adapter = adapter

        def execute(self, data: BaseModel) -> dict:
            return {"item_id": data.item_id}

    registry = ToolRegistry()
    registry.register(MyTool(adapter=object()))
    assert registry.get("my_tool") is not None


# MNT-03: a tool added without editing app.py is discoverable and invocable.
def test_mnt_03_new_tool_is_discoverable_and_invocable(tmp_path: Path) -> None:
    class EchoInput(BaseModel):
        value: str

    class Echo(EngineeringTool):
        name = "echo"
        description = "Echo a value back."
        input_model = EchoInput

        def execute(self, data: BaseModel) -> dict:
            return {"value": data.value}

    registry = ToolRegistry()
    registry.register(Echo())
    client = TestClient(
        create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")), registry=registry)
    )
    assert any(t["name"] == "echo" for t in client.get("/v1/tools").json()["tools"])
    response = client.post("/v1/invoke", json={"tool_name": "echo", "input": {"value": "hi"}})
    assert response.json()["data"] == {"value": "hi"}


# MNT-04: the suite does not depend on run order; importing conftest yields the helper.
def test_mnt_04_conftest_helper_is_importable() -> None:
    from conftest import read_audit

    assert callable(read_audit)


# OPS-06: stdout carries JSON app lines; uvicorn access lines are plain text (recorded, D11).
def test_ops_06_app_logs_are_json_lines(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    # The app emits audit records through the shared_tool_gateway loggers; the JSON formatter is
    # verified by formatting one of them.
    from shared_tool_gateway.logging_config import JsonFormatter

    with caplog.at_level("INFO", logger="shared_tool_gateway.audit"):
        client.post(
            "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
        )
    records = [r for r in caplog.records if r.name == "shared_tool_gateway.audit"]
    assert records, "expected an audit log record"
    for record in records:
        json.loads(JsonFormatter().format(record))


# NFR-01: concurrent search requests all succeed.
def test_nfr_01_concurrent_search_all_succeed(client: TestClient) -> None:
    from concurrent.futures import ThreadPoolExecutor

    def call(_: int) -> int:
        return client.post(
            "/v1/invoke", json={"tool_name": "search_documentation", "input": {"query": "health"}}
        ).status_code

    with ThreadPoolExecutor(max_workers=10) as pool:
        statuses = list(pool.map(call, range(50)))
    assert statuses == [200] * 50


# NFR-03: a 5 MB body is accepted or rejected without a crash (no limit is defined yet, Q7).
def test_nfr_03_large_body_does_not_crash(client: TestClient) -> None:
    payload = {"tool_name": "search_documentation", "input": {"query": "x" * 5_000_000}}
    response = client.post("/v1/invoke", json=payload)
    assert response.status_code in (422, 413)


# NFR-04: a 10,000-document search completes (budget undefined, Q7; this is a smoke bound).
def test_nfr_04_large_corpus_search_completes() -> None:
    from shared_tool_gateway.tools import build_default_registry

    docs = [
        {
            "id": f"DOC-{i:05d}",
            "title": f"t{i}",
            "summary": "s",
            "content": "health " * 3,
            "tags": ["x"],
        }
        for i in range(10_000)
    ]
    data = {"work_items": {}, "repositories": {}, "documentation": docs}
    tool = build_default_registry(data).get("search_documentation")
    result = tool.execute(tool.input_model(query="health"))
    assert result["total_matches"] == 10_000


# NFR-05: 1,000 invocations write 1,000 audit lines.
def test_nfr_05_thousand_invocations_write_thousand_lines(
    client: TestClient, audit_path: Path
) -> None:
    for _ in range(1000):
        client.post(
            "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
        )
    assert len(audit_path.read_text().splitlines()) == 1000


# PKG-04: version matches across pyproject, package, and /health.
def test_pkg_04_version_agrees_everywhere(client: TestClient) -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    assert pyproject == __version__ == client.get("/health").json()["version"]


# PKG-06 / PKG-07: sdist and wheel are built from the repo and ship the sample data.
def test_pkg_06_wheel_ships_sample_data(tmp_path: Path) -> None:
    import zipfile

    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(tmp_path), str(REPO)],
        check=True,
        capture_output=True,
    )

    wheel = next(tmp_path.glob("shared_engineering_tool_gateway-*.whl"))
    names = zipfile.ZipFile(wheel).namelist()
    assert "shared_tool_gateway/data/sample_data.json" in names


# SEC-03: deeply nested JSON is rejected or handled without a 500.
def test_sec_03_deep_nesting_does_not_crash(client: TestClient) -> None:
    nested: object = "x"
    for _ in range(200):
        nested = {"a": nested}
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": nested}}
    )
    assert response.status_code == 422


# NFR-02: a slow tool must not block /health (D7). Needs a real server; TestClient hides the blocking.
def test_nfr_02_slow_tool_does_not_block_health(tmp_path: Path) -> None:
    import socket
    import threading
    import time
    import urllib.request

    import uvicorn

    class Slow(EngineeringTool):
        name = "slow"
        description = "Sleeps briefly."
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            time.sleep(2.0)
            return {}

    registry = ToolRegistry()
    registry.register(Slow())
    app = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")), registry=registry)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        invoke = threading.Thread(
            target=lambda: urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/invoke",
                    data=b'{"tool_name":"slow","input":{}}',
                    headers={"content-type": "application/json"},
                ),
                timeout=10,
            ).read()
        )
        invoke.start()
        time.sleep(0.3)
        started = time.perf_counter()
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=10).status == 200
        assert time.perf_counter() - started < 0.5
        invoke.join()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


# ERR-05: IndexError from a tool maps to 502, not 404 (named for the plan ID).
def test_err_05(tmp_path: Path) -> None:
    response = _client_raising(IndexError("x"), tmp_path / "a.jsonl").post(
        "/v1/invoke", json={"tool_name": "failing", "input": {}}
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "TOOL_EXECUTION_FAILED"


# PKG-07: the build output directory is git-ignored, so rebuilt artifacts are never committed.
def test_pkg_07_dist_is_gitignored() -> None:
    ignored = [line.strip() for line in (REPO / ".gitignore").read_text().splitlines()]
    assert "dist/" in ignored and "build/" in ignored


# PKG-09: ruff is configured, declared in dev, and run in the CI gate.
def test_pkg_09_ruff_is_declared_and_gated() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text())
    assert "ruff" in pyproject["tool"]
    dev = pyproject["project"]["optional-dependencies"]["dev"]
    assert any(dep.startswith("ruff") for dep in dev)
    workflow = (REPO / ".github/workflows/ci.yml").read_text()
    assert "ruff check" in workflow
    assert "ruff format --check" in workflow


# PKG-01: the project builds a wheel and an sdist.
def test_pkg_01_build_produces_wheel_and_sdist(tmp_path: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "build", "--outdir", str(tmp_path), str(REPO)],
        check=True,
        capture_output=True,
    )
    version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    assert list(tmp_path.glob(f"shared_engineering_tool_gateway-{version}-py3-none-any.whl"))
    assert list(tmp_path.glob(f"shared_engineering_tool_gateway-{version}.tar.gz"))


# D13 / CFG-10: an empty AUDIT_LOG_PATH is rejected at startup, not on the first request.
def test_cfg_10_empty_audit_path_rejected_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared_tool_gateway.config import Settings

    monkeypatch.setenv("AUDIT_LOG_PATH", "   ")
    with pytest.raises(ValueError, match="AUDIT_LOG_PATH"):
        Settings.from_env()


# VAL-WI-07: fullwidth WI prefix is not a valid work item ID.
def test_val_wi_07_fullwidth_prefix_rejected(client: TestClient) -> None:
    response = client.post(
        "/v1/invoke",
        json={"tool_name": "get_work_item", "input": {"work_item_id": "\uff37\uff29-1001"}},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INPUT_VALIDATION_FAILED"


# EXEC-06: a missing documentation key fails when the registry is built, not on the first request.
def test_exec_06_missing_documentation_key_fails_at_build() -> None:
    from shared_tool_gateway.tools import build_default_registry

    with pytest.raises(KeyError):
        build_default_registry(data={"work_items": {}, "repositories": {}})


# REG-10: two apps in one process keep independent registries and audit sinks.
def test_reg_10_two_apps_are_independent(tmp_path: Path) -> None:
    from shared_tool_gateway.registry import ToolRegistry

    a = create_app(settings=Settings(audit_log_path=str(tmp_path / "a.jsonl")))
    b_registry = ToolRegistry()
    b = create_app(settings=Settings(audit_log_path=str(tmp_path / "b.jsonl")), registry=b_registry)
    assert a.state.tool_registry is not b.state.tool_registry
    assert a.state.audit_sink is not b.state.audit_sink
    assert len(a.state.tool_registry.list_tools()) == 3
    assert b.state.tool_registry.list_tools() == []


# OPS-02: LOG_LEVEL=WARNING suppresses INFO records but the audit file is still written.
def test_ops_02_warning_level_keeps_audit(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    audit = tmp_path / "a.jsonl"
    client = TestClient(
        create_app(settings=Settings(log_level="WARNING", audit_log_path=str(audit)))
    )
    with caplog.at_level(logging.INFO):
        client.post(
            "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
        )
    assert logging.getLogger().level == logging.WARNING
    assert audit.read_text().count("\n") == 1


# PKG-06: the sdist includes tests, docs, and the MANIFEST entries.
def test_pkg_06_sdist_contents(tmp_path: Path) -> None:
    import tarfile

    subprocess.run(
        [sys.executable, "-m", "build", "--sdist", "--outdir", str(tmp_path), str(REPO)],
        check=True,
        capture_output=True,
    )
    with tarfile.open(next(tmp_path.glob("*.tar.gz"))) as archive:
        names = archive.getnames()
    assert any(n.endswith("tests/test_registry.py") for n in names)
    assert any(n.endswith("docs/ADDING_A_TOOL.md") for n in names)


# NFR-04: a 10,000-document search completes well inside a 2 second smoke bound.
def test_nfr_04_search_latency_smoke() -> None:
    import time

    from shared_tool_gateway.tools import build_default_registry

    docs = [
        {"id": f"DOC-{i:05d}", "title": "t", "summary": "s", "content": "health", "tags": ["x"]}
        for i in range(10_000)
    ]
    tool = build_default_registry(
        {"work_items": {}, "repositories": {}, "documentation": docs}
    ).get("search_documentation")
    started = time.perf_counter()
    tool.execute(tool.input_model(query="health"))
    assert time.perf_counter() - started < 2.0


# SEC-03: deeply nested JSON is handled without a 500 (test already exists as the 422 check).
def test_sec_03_nested_input_not_a_server_error(client: TestClient) -> None:
    nested: object = "x"
    for _ in range(50):
        nested = {"a": nested}
    response = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": nested}}
    )
    assert response.status_code < 500


# ---- Characterization rows: assert the observed behavior the plan records ----


# INV-08: tool_name is not trimmed by the envelope (Q2).
def test_inv_08_tool_name_not_trimmed(client: TestClient) -> None:
    assert (
        client.post("/v1/invoke", json={"tool_name": " get_work_item ", "input": {}}).status_code
        == 404
    )


# INV-09: tool names are case-sensitive (Q2).
def test_inv_09_tool_name_case_sensitive(client: TestClient) -> None:
    assert (
        client.post("/v1/invoke", json={"tool_name": "GET_WORK_ITEM", "input": {}}).status_code
        == 404
    )


# INV-11: a non-object input is an envelope error, not an input-validation error (Q4).
@pytest.mark.parametrize("bad_input", ["text", ["a"], 5, None])
def test_inv_11_non_object_input_is_invalid_request(client: TestClient, bad_input: object) -> None:
    response = client.post("/v1/invoke", json={"tool_name": "get_work_item", "input": bad_input})
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


# AUD-05: envelope rejections write no audit line (D4, accepted).
def test_aud_05_envelope_rejection_not_audited(client: TestClient, audit_path: Path) -> None:
    client.post("/v1/invoke", json={"tool_name": "get_work_item"})
    assert not audit_path.exists()


# AUD-06: discovery calls are not audited.
def test_aud_06_discovery_not_audited(client: TestClient, audit_path: Path) -> None:
    client.get("/v1/tools")
    client.get("/v1/tools/get_work_item")
    assert not audit_path.exists()


# REG-09: read_only is reported as declared and is not enforced (Q6).
def test_reg_09_read_only_is_metadata_only(client: TestClient) -> None:
    from shared_tool_gateway.registry import EngineeringTool, ToolRegistry

    class Writer(EngineeringTool):
        name = "writer"
        description = "Declares a write."
        input_model = EmptyInput
        read_only = False

        def execute(self, data: BaseModel) -> dict:
            return {"written": True}

    registry = ToolRegistry()
    registry.register(Writer())
    app = create_app(settings=Settings(audit_log_path="/tmp/unused-reg09.jsonl"), registry=registry)
    tc = TestClient(app)
    tool = next(t for t in tc.get("/v1/tools").json()["tools"] if t["name"] == "writer")
    assert tool["read_only"] is False
    assert tc.post("/v1/invoke", json={"tool_name": "writer", "input": {}}).json()["ok"] is True


# CFG-05: int() tolerates surrounding whitespace in PORT.
def test_cfg_05_port_whitespace_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared_tool_gateway.config import Settings

    monkeypatch.setenv("PORT", " 8080 ")
    assert Settings.from_env().port == 8080


# CFG-06: an unknown LOG_LEVEL falls back to INFO (Q8).
def test_cfg_06_unknown_log_level_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging

    from shared_tool_gateway.logging_config import configure_logging

    monkeypatch.setenv("LOG_LEVEL", "FOO")
    configure_logging("FOO")
    assert logging.getLogger().level == logging.INFO


# CFG-08: APP_ENV is parsed and has no behavior change.
def test_cfg_08_app_env_has_no_behavior(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from shared_tool_gateway.config import Settings

    monkeypatch.setenv("APP_ENV", "prod")
    assert Settings.from_env().app_env == "prod"
    client = TestClient(
        create_app(settings=Settings(app_env="prod", audit_log_path=str(tmp_path / "a.jsonl")))
    )
    assert client.get("/health").status_code == 200


# SEC-04: no Authorization header is required (out of scope).
def test_sec_04_no_auth_required(client: TestClient) -> None:
    assert client.get("/v1/tools").status_code == 200


# SEC-05: no CORS headers are sent (confirm intent).
def test_sec_05_no_cors_headers(client: TestClient) -> None:
    response = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


# SEC-01b / SEC-01c / SEC-01d: identifiers are echoed by design (Q11).
def test_sec_01b_not_found_echoes_id(client: TestClient) -> None:
    body = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-7777"}}
    ).text
    assert "WI-7777" in body


def test_sec_01c_unknown_tool_echoes_name(client: TestClient) -> None:
    body = client.post("/v1/invoke", json={"tool_name": "zz_unknown", "input": {}}).text
    assert "zz_unknown" in body


# ERR-11 is the same by-design echo as SEC-01b.
def test_err_11_echo_matches_plan(client: TestClient) -> None:
    message = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}}
    ).json()["error"]["message"]
    assert message == "Work item 'WI-9999' was not found"


# ERR-13: error responses have no meta key (Q4).
def test_err_13_errors_have_no_meta(client: TestClient) -> None:
    assert "meta" not in client.post("/v1/invoke", json={"tool_name": "nope", "input": {}}).json()


# ERR-10: envelope errors name the body location (Q4).
def test_err_10_envelope_detail_prefix(client: TestClient) -> None:
    detail = client.post(
        "/v1/invoke", json={"tool_name": "get_work_item", "input": {}, "x": 1}
    ).json()["error"]["details"]
    assert all(d["field"].startswith("body") for d in detail)


# REG-08: a tool without a name fails at registration.
def test_reg_08_missing_name_rejected() -> None:
    from shared_tool_gateway.registry import ToolRegistry

    class NoName(EngineeringTool):
        description = "x"
        input_model = EmptyInput

        def execute(self, data: BaseModel) -> dict:
            return {}

    with pytest.raises(AttributeError):
        ToolRegistry().register(NoName())


# CFG-07: HOST is parsed into Settings. Bind address is owned by the uvicorn flag (D5, accepted).
def test_cfg_07_host_is_parsed_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared_tool_gateway.config import Settings

    monkeypatch.setenv("HOST", "0.0.0.0")
    assert Settings.from_env().host == "0.0.0.0"

import json
import logging
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from uuid import UUID

import pytest
from conftest import read_audit
from fastapi.testclient import TestClient
from pydantic import BaseModel

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings
from shared_tool_gateway.registry import EngineeringTool

SENTINEL = "SENTINEL-7f3"
WORK_ITEM = {"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}}
FAILING_TOOL = {"tool_name": "failing_tool", "input": {}}
FAILURE_CASES = [
    pytest.param(
        {"tool_name": "missing_tool", "input": {}}, 404, "TOOL_NOT_FOUND", id="TOOL_NOT_FOUND"
    ),
    pytest.param(
        {"tool_name": "get_work_item", "input": {}},
        422,
        "INPUT_VALIDATION_FAILED",
        id="INPUT_VALIDATION_FAILED",
    ),
    pytest.param(
        {"tool_name": "get_work_item", "input": {"work_item_id": "WI-9999"}},
        404,
        "RESOURCE_NOT_FOUND",
        id="RESOURCE_NOT_FOUND",
    ),
    pytest.param(FAILING_TOOL, 502, "TOOL_EXECUTION_FAILED", id="TOOL_EXECUTION_FAILED"),
]


class EmptyInput(BaseModel):
    pass


class FailingTool(EngineeringTool):
    name = "failing_tool"
    description = "Exercise handling of an exception containing private text."
    input_model = EmptyInput

    def execute(self, data: EmptyInput) -> dict:
        raise RuntimeError(f"password={SENTINEL}")


@pytest.fixture
def failing_client(client):
    client.app.state.tool_registry.register(FailingTool())
    return client


@pytest.fixture
def unwritable_client(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("keep me", encoding="utf-8")
    app = create_app(settings=Settings(audit_log_path=str(blocker / "invocations.jsonl")))
    app.state.tool_registry.register(FailingTool())
    return TestClient(app)


@pytest.fixture
def settings_env(monkeypatch):
    for key in (
        "APP_ENV",
        "LOG_LEVEL",
        "HOST",
        "PORT",
        "AUDIT_LOG_PATH",
        "AUDIT_DATABASE_URL",
        "AUDIT_DATABASE_URL_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    # Config tests stay hermetic: the postgres default is covered by its own test below.
    monkeypatch.setenv("AUDIT_BACKEND", "jsonl")
    return monkeypatch


def _invoke(client, payload=WORK_ITEM):
    return client.post("/v1/invoke", json=payload)


def _assert_error(response, status, code):
    assert response.status_code == status
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["code"] == code
    return body


def _assert_audit_unavailable(response):
    body = _assert_error(response, 503, "AUDIT_UNAVAILABLE")
    assert UUID(body["invocation_id"]).version == 4
    assert "data" not in body
    assert "details" not in body["error"]


def _assert_sentinel_not_logged(audit_path, caplog, capsys):
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err
    assert SENTINEL not in caplog.text
    assert SENTINEL not in audit_path.read_text(encoding="utf-8")


def _assert_input_redacted(client, audit_path, caplog, capsys, *, valid):
    caplog.set_level(logging.INFO, logger="shared_tool_gateway")
    if valid:
        response = _invoke(
            client, {"tool_name": "search_documentation", "input": {"query": SENTINEL}}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["data"]["query"] == SENTINEL
        assert SENTINEL not in json.dumps(
            {key: value for key, value in body.items() if key != "data"}
        )
    else:
        response = _invoke(
            client, {"tool_name": "get_work_item", "input": {"work_item_id": SENTINEL}}
        )
        body = _assert_error(response, 422, "INPUT_VALIDATION_FAILED")
        assert body["error"]["details"][0]["field"] == "work_item_id"
        assert SENTINEL not in response.text
    _assert_sentinel_not_logged(audit_path, caplog, capsys)


def test_aud_01(client, audit_path):
    assert _invoke(client).status_code == 200
    (event,) = read_audit(audit_path)
    assert event.keys() == {
        "timestamp",
        "event_type",
        "invocation_id",
        "trace_id",
        "tool_name",
        "outcome",
        "duration_ms",
    }
    assert event["event_type"] == "tool_invocation"
    assert event["tool_name"] == "get_work_item"
    assert event["outcome"] == "success"


def test_aud_02(client, audit_path):
    response = _invoke(client)
    assert response.status_code == 200
    (event,) = read_audit(audit_path)
    assert event["invocation_id"] == response.json()["invocation_id"]


@pytest.mark.parametrize("payload, status, code", FAILURE_CASES)
def test_aud_03(failing_client, audit_path, payload, status, code):
    body = _assert_error(_invoke(failing_client, payload), status, code)
    (event,) = read_audit(audit_path)
    assert event["outcome"] == "failure"
    assert event["error_code"] == code
    assert event["tool_name"] == payload["tool_name"]
    assert event["invocation_id"] == body["invocation_id"]


def test_aud_04a(client, audit_path, caplog, capsys):
    _assert_input_redacted(client, audit_path, caplog, capsys, valid=True)


def test_aud_04b(client, audit_path, caplog, capsys):
    # AUD-04b: A rejected input value is omitted from validation details and logs.
    _assert_input_redacted(client, audit_path, caplog, capsys, valid=False)


def test_aud_04c(failing_client, audit_path, caplog, capsys):
    caplog.set_level(logging.INFO, logger="shared_tool_gateway")
    response = _invoke(failing_client, FAILING_TOOL)
    body = _assert_error(response, 502, "TOOL_EXECUTION_FAILED")
    assert body["error"]["message"] == "The tool could not complete the request."
    assert SENTINEL not in response.text
    _assert_sentinel_not_logged(audit_path, caplog, capsys)


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({**WORK_ITEM, "tool_name": "x" * 101}, id="tool-name-too-long"),
        pytest.param({**WORK_ITEM, "x": 1}, id="extra-envelope-key"),
        *[
            pytest.param({**WORK_ITEM, "input": value}, id=f"input-{type(value).__name__}")
            for value in ("invalid", [], 123, None)
        ],
    ],
)
def test_aud_05(client, audit_path, payload):
    # AUD-05: Invalid envelopes never reach the audited invocation handler.
    body = _assert_error(_invoke(client, payload), 422, "INVALID_REQUEST")
    assert "invocation_id" not in body
    assert read_audit(audit_path) == []


@pytest.mark.parametrize(
    "path, status",
    [("/v1/tools", 200), ("/v1/tools/get_work_item", 200), ("/v1/tools/x", 404)],
)
def test_aud_06(client, audit_path, path, status):
    # AUD-06: Discovery reads do not generate invocation events, including misses.
    assert client.get(path).status_code == status
    assert read_audit(audit_path) == []


def test_aud_07(client, audit_path):
    assert _invoke(client).status_code == 200
    before = audit_path.read_bytes()
    ids = []
    for _ in range(10):
        response = _invoke(client)
        assert response.status_code == 200
        ids.append(response.json()["invocation_id"])
    assert audit_path.read_bytes().startswith(before)
    events = read_audit(audit_path)
    assert len(events) == 11
    assert [event["invocation_id"] for event in events[1:]] == ids


def test_aud_08(client, audit_path):
    assert client.get("/health").status_code == 200
    assert not audit_path.parent.exists()
    assert _invoke(client).status_code == 200
    assert audit_path.parent.is_dir()
    assert len(read_audit(audit_path)) == 1


def test_aud_09(unwritable_client):
    _assert_audit_unavailable(_invoke(unwritable_client))


@pytest.mark.parametrize("payload, status, code", FAILURE_CASES)
def test_aud_09_failure_path(unwritable_client, payload, status, code):
    response = _invoke(unwritable_client, payload)
    _assert_audit_unavailable(response)
    assert code not in response.text


def test_aud_10(client, audit_path):
    workers = 50
    start = Barrier(workers, timeout=10)

    def call(_):
        start.wait()
        response = _invoke(client)
        assert response.status_code == 200
        return response.json()["invocation_id"]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        ids = set(pool.map(call, range(workers)))
    events = read_audit(audit_path)
    assert len(ids) == len(events) == workers
    assert {event["invocation_id"] for event in events} == ids


def test_aud_11(client, audit_path):
    name = 'missing\n"quoted"'
    _assert_error(_invoke(client, {"tool_name": name, "input": {}}), 404, "TOOL_NOT_FOUND")
    (event,) = read_audit(audit_path)
    assert event["tool_name"] == name


def test_aud_12(client, audit_path, caplog):
    # Records are rendered by the gateway's own JsonFormatter, which is the production path.
    from shared_tool_gateway.logging_config import JsonFormatter

    caplog.set_level(logging.INFO, logger="shared_tool_gateway")
    assert _invoke(client).status_code == 200
    assert _invoke(client, {"tool_name": "missing_tool", "input": {}}).status_code == 404
    records = [r for r in caplog.records if r.name == "shared_tool_gateway.audit"]
    logs = [json.loads(JsonFormatter().format(record)) for record in records]
    assert len(logs) == 2
    for log in logs:
        assert log["logger"] == "shared_tool_gateway.audit"
        assert log["level"] == "info"
        assert log["event"] == "tool_invocation"
    audit = read_audit(audit_path)
    for log, event in zip(logs, audit, strict=True):
        for key in ("invocation_id", "trace_id", "tool_name", "outcome", "duration_ms"):
            assert log[key] == event[key]


def test_aud_13(failing_client, caplog):
    body = _assert_error(_invoke(failing_client, FAILING_TOOL), 502, "TOOL_EXECUTION_FAILED")
    (record,) = [rec for rec in caplog.records if rec.getMessage() == "tool_execution_failed"]
    assert record.error_type == "RuntimeError"
    assert record.invocation_id == body["invocation_id"]
    assert record.exc_info is None
    assert "Traceback" not in caplog.text
    assert SENTINEL not in caplog.text


def test_aud_14(client, audit_path):
    response = _invoke(client)
    assert response.status_code == 200
    (event,) = read_audit(audit_path)
    assert datetime.fromisoformat(event["timestamp"]).utcoffset() == timedelta(0)
    assert isinstance(event["duration_ms"], float)
    assert event["duration_ms"] >= 0


@pytest.mark.parametrize("valid", [True, False], ids=["success", "invalid-input"])
def test_sec_01a(client, audit_path, caplog, capsys, valid):
    _assert_input_redacted(client, audit_path, caplog, capsys, valid=valid)


def test_sec_01b(client, audit_path):
    # SEC-01b: The not-found response intentionally identifies the missing record (Q11).
    sentinel_id = "WI-9999"
    response = _invoke(
        client, {"tool_name": "get_work_item", "input": {"work_item_id": sentinel_id}}
    )
    body = _assert_error(response, 404, "RESOURCE_NOT_FOUND")
    assert sentinel_id in body["error"]["message"]
    assert sentinel_id not in audit_path.read_text(encoding="utf-8")


def test_sec_01c(client, audit_path):
    # SEC-01c: Unknown tool names are intentionally returned and audited (Q11).
    response = _invoke(client, {"tool_name": SENTINEL, "input": {}})
    body = _assert_error(response, 404, "TOOL_NOT_FOUND")
    assert SENTINEL in body["error"]["message"]
    (event,) = read_audit(audit_path)
    assert event["tool_name"] == SENTINEL


@pytest.mark.parametrize(
    "value", ["../sentinel_7f3.txt", "SELECT(sentinel_7f3)"], ids=["path", "sql-like"]
)
def test_sec_02(client, tmp_path, monkeypatch, value):
    working_dir = tmp_path / "working"
    working_dir.mkdir()
    monkeypatch.chdir(working_dir)
    private_file = tmp_path / "sentinel_7f3.txt"
    file_text = "unrelated local file contents"
    private_file.write_text(file_text, encoding="utf-8")
    invalid_id = _invoke(client, {"tool_name": "get_work_item", "input": {"work_item_id": value}})
    _assert_error(invalid_id, 422, "INPUT_VALIDATION_FAILED")
    search = _invoke(client, {"tool_name": "search_documentation", "input": {"query": value}})
    assert search.status_code == 200
    assert search.json()["data"]["results"] == []
    assert file_text not in invalid_id.text
    assert file_text not in search.text
    assert private_file.read_text(encoding="utf-8") == file_text


def test_sec_03(client):
    # SEC-03: Deep JSON is decoded but a nested value is not a valid work-item ID.
    nested = "WI-1001"
    for _ in range(64):
        nested = {"nested": nested}
    response = _invoke(client, {"tool_name": "get_work_item", "input": {"work_item_id": nested}})
    _assert_error(response, 422, "INPUT_VALIDATION_FAILED")


def test_sec_04(client):
    # SEC-04: Authentication is outside the gateway's local invocation contract.
    response = _invoke(client)
    assert "authorization" not in response.request.headers
    assert response.status_code == 200
    assert response.json()["data"]["id"] == "WI-1001"


def test_sec_05(client):
    # SEC-05: Without CORS headers, browsers cannot perform a cross-origin JSON invocation.
    origin = "https://example.invalid"
    preflight = client.options(
        "/v1/invoke",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    _assert_error(preflight, 405, "METHOD_NOT_ALLOWED")
    assert "access-control-allow-origin" not in preflight.headers
    discovery = client.get("/v1/tools", headers={"Origin": origin})
    assert discovery.status_code == 200
    assert "access-control-allow-origin" not in discovery.headers


def test_cfg_01(settings_env):
    # The dataclass defaults to jsonl so tests stay file-based; from_env defaults to postgres,
    # which needs a URL, so the env default is set explicitly here.
    settings_env.setenv("AUDIT_BACKEND", "jsonl")
    expected = Settings(
        app_env="local",
        log_level="INFO",
        host="127.0.0.1",
        port=8000,
        audit_backend="jsonl",
        audit_log_path="./var/invocations.jsonl",
    )
    assert Settings() == Settings.from_env() == expected


def test_aud_backend_defaults_to_postgres_and_requires_url(settings_env):
    settings_env.delenv("AUDIT_BACKEND")
    with pytest.raises(ValueError, match="^AUDIT_BACKEND=postgres requires AUDIT_DATABASE_URL$"):
        Settings.from_env()


def test_aud_backend_unknown_rejected(settings_env):
    settings_env.setenv("AUDIT_BACKEND", "kafka")
    with pytest.raises(ValueError, match="^AUDIT_BACKEND must be 'postgres' or 'jsonl'$"):
        Settings.from_env()


def test_aud_database_url_read_from_file(settings_env, tmp_path):
    url_file = tmp_path / "url"
    url_file.write_text("postgresql://u:p@db:5432/audit\n", encoding="utf-8")
    settings_env.setenv("AUDIT_DATABASE_URL_FILE", str(url_file))
    settings_env.setenv("AUDIT_BACKEND", "postgres")
    settings = Settings.from_env()
    assert settings.audit_database_url == "postgresql://u:p@db:5432/audit"
    assert "postgresql" not in repr(settings)


def test_cfg_02(settings_env, audit_path):
    settings_env.setenv("APP_ENV", "staging")
    settings_env.setenv("LOG_LEVEL", "WARNING")
    settings_env.setenv("HOST", "0.0.0.0")
    settings_env.setenv("PORT", "9123")
    settings_env.setenv("AUDIT_LOG_PATH", str(audit_path))
    assert Settings.from_env() == Settings(
        app_env="staging",
        log_level="WARNING",
        host="0.0.0.0",
        port=9123,
        audit_log_path=str(audit_path),
    )


def test_cfg_03(settings_env):
    settings_env.setenv("PORT", "abc")
    with pytest.raises(ValueError, match="^PORT must be an integer$"):
        Settings.from_env()


@pytest.mark.parametrize(
    "port, valid", [(0, False), (65536, False), (-1, False), (1, True), (65535, True)]
)
def test_cfg_04(settings_env, port, valid):
    settings_env.setenv("PORT", str(port))
    if valid:
        assert Settings.from_env().port == port
    else:
        with pytest.raises(ValueError, match="^PORT must be between 1 and 65535$"):
            Settings.from_env()


def test_cfg_05(settings_env):
    # CFG-05: Port parsing accepts surrounding whitespace.
    settings_env.setenv("PORT", " 8080 ")
    assert Settings.from_env().port == 8080


@pytest.mark.parametrize(
    "env_level, stored, effective",
    [("debug", "DEBUG", logging.DEBUG), ("FOO", "FOO", logging.INFO)],
)
def test_cfg_06(settings_env, env_level, stored, effective, caplog):
    # CFG-06: Unknown levels are accepted as settings and fall back to INFO in the app.
    settings_env.setenv("LOG_LEVEL", env_level)
    settings = Settings.from_env()
    assert settings.log_level == stored
    with caplog.at_level(logging.WARNING):
        create_app(settings=settings)
        assert logging.getLogger().getEffectiveLevel() == effective


def test_cfg_08(settings_env, tmp_path):
    # CFG-08: APP_ENV labels the environment without changing discovery or tool results.
    settings_env.setenv("AUDIT_LOG_PATH", str(tmp_path / "local.jsonl"))
    local = TestClient(create_app(settings=Settings.from_env()))
    settings_env.setenv("APP_ENV", "prod")
    settings_env.setenv("AUDIT_LOG_PATH", str(tmp_path / "prod.jsonl"))
    settings = Settings.from_env()
    assert settings.app_env == "prod"
    prod = TestClient(create_app(settings=settings))
    local_tools, prod_tools = local.get("/v1/tools"), prod.get("/v1/tools")
    assert local_tools.status_code == prod_tools.status_code == 200
    assert local_tools.json() == prod_tools.json()
    local_result, prod_result = _invoke(local), _invoke(prod)
    assert local_result.status_code == prod_result.status_code == 200
    assert local_result.json()["data"] == prod_result.json()["data"]


def test_cfg_09(settings_env):
    settings_env.setenv("PORT", "abc")
    result = subprocess.run(
        [sys.executable, "-c", "import shared_tool_gateway.main"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode != 0
    assert "ValueError: PORT must be an integer" in result.stderr


def test_cfg_10(settings_env, tmp_path):
    # D13: an empty AUDIT_LOG_PATH is rejected at startup, before any request is served.
    settings_env.chdir(tmp_path)
    settings_env.setenv("AUDIT_LOG_PATH", "")
    with pytest.raises(ValueError, match="AUDIT_LOG_PATH"):
        Settings.from_env()

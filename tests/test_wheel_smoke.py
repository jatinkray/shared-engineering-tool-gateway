"""Build the wheel, install it into a fresh venv with no dev extras, and exercise the entry points.

This catches packaging defects that the in-repo test environment hides, such as a runtime dependency
that is installed locally but not declared (structlog, found this way).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory):
    dist = tmp_path_factory.mktemp("dist")
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist), str(REPO)],
        check=True,
        capture_output=True,
    )
    wheel = next(dist.glob("*.whl"))
    venv = tmp_path_factory.mktemp("venv") / "env"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    subprocess.run(
        [str(bin_dir / "python"), "-m", "pip", "install", "-q", str(wheel)],
        check=True,
        capture_output=True,
    )
    return venv


def _bin(venv: Path, name: str) -> str:
    return str(venv / ("Scripts" if os.name == "nt" else "bin") / name)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# SMOKE-01: the installed wheel has no dev tools, and the app imports from the installed package.
def test_smoke_01_runtime_install_without_dev_extras(installed_wheel: Path) -> None:
    check = (
        "import importlib.util as u;"
        "assert u.find_spec('pytest') is None, 'pytest leaked into runtime';"
        "assert u.find_spec('ruff') is None, 'ruff leaked into runtime';"
        "import shared_tool_gateway as s; print(s.__version__)"
    )
    out = subprocess.run(
        [str(installed_wheel / ("Scripts" if os.name == "nt" else "bin") / "python"), "-c", check],
        check=True,
        capture_output=True,
        text=True,
    )
    version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    assert out.stdout.strip() == version


# SMOKE-02: the HTTP entry point serves /health, /v1/tools, and /v1/invoke, with JSON-only stdout.
def test_smoke_02_http_entrypoint(installed_wheel: Path, tmp_path: Path) -> None:
    port = _free_port()
    env = {
        **os.environ,
        "PORT": str(port),
        "AUDIT_BACKEND": "jsonl",
        "AUDIT_LOG_PATH": str(tmp_path / "a.jsonl"),
    }
    proc = subprocess.Popen(
        [_bin(installed_wheel, "shared-tool-gateway-serve")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        _wait_for(f"{base}/health")
        assert json.loads(_get(f"{base}/health"))["status"] == "ok"
        names = {t["name"] for t in json.loads(_get(f"{base}/v1/tools"))["tools"]}
        assert names == {"get_work_item", "get_repository_info", "search_documentation"}
        body = _post(
            f"{base}/v1/invoke",
            {"tool_name": "get_work_item", "input": {"work_item_id": "WI-1001"}},
        )
        assert json.loads(body)["ok"] is True
    finally:
        proc.terminate()
        stdout, stderr = proc.communicate(timeout=15)
    assert stdout == "", "HTTP server wrote to stdout"
    for line in stderr.splitlines():
        if line.strip():
            json.loads(line)


# SMOKE-03: the stdio entry point answers initialize on stdout and keeps stderr JSON-only.
def test_smoke_03_stdio_entrypoint(installed_wheel: Path, tmp_path: Path) -> None:
    env = {**os.environ, "AUDIT_BACKEND": "jsonl", "AUDIT_LOG_PATH": str(tmp_path / "s.jsonl")}
    request = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "smoke", "version": "1"},
            },
        }
    )
    proc = subprocess.run(
        [_bin(installed_wheel, "shared-tool-gateway-mcp")],
        input=request + "\n",
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    frames = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert frames and frames[0]["id"] == 1
    assert frames[0]["result"]["serverInfo"]["name"] == "shared-engineering-tool-gateway"
    for line in proc.stderr.splitlines():
        if line.strip():
            json.loads(line)


def _get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read().decode()


def _post(url: str, payload: dict) -> str:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read().decode()


def _wait_for(url: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _get(url)
            return
        except OSError:
            time.sleep(0.2)
    raise TimeoutError(url)

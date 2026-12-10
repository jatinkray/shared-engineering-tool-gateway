from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shared_tool_gateway.app import create_app
from shared_tool_gateway.config import Settings


@pytest.fixture()
def audit_path(tmp_path: Path) -> Path:
    return tmp_path / "audit" / "invocations.jsonl"


@pytest.fixture()
def client(audit_path: Path) -> TestClient:
    app = create_app(
        settings=Settings(audit_log_path=str(audit_path)),
    )
    return TestClient(app)


def read_audit(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

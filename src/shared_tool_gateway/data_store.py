"""Loads fictional, read-only sample data shipped with the package."""

from __future__ import annotations

import json
from importlib.resources import files
from typing import Any


def load_sample_data() -> dict[str, Any]:
    data_file = files("shared_tool_gateway").joinpath("data/sample_data.json")
    data: dict[str, Any] = json.loads(data_file.read_text(encoding="utf-8"))
    return data

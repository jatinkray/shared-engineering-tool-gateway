"""Tool abstraction and registry."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from typing import Any, TypeVar

from pydantic import BaseModel

InputT = TypeVar("InputT", bound=BaseModel)


class ResourceNotFoundError(Exception):
    """Raised by a tool when the requested record does not exist. Mapped to HTTP 404."""


class EngineeringTool(ABC):
    """Implementation-independent contract every gateway tool must satisfy."""

    name: str
    description: str
    input_model: type[BaseModel]
    read_only: bool = True

    @abstractmethod
    def execute(self, data: BaseModel) -> dict[str, Any]:
        """Execute the tool and return JSON-serializable data."""

    def metadata(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "read_only": self.read_only,
            "input_schema": self.input_model.model_json_schema(),
        }


class ToolRegistry:
    """In-memory registry; adding a tool does not change the API layer."""

    def __init__(self) -> None:
        self._tools: dict[str, EngineeringTool] = {}

    def register(self, tool: EngineeringTool) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", tool.name):
            raise ValueError("Tool names must be lowercase snake_case identifiers")
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        input_model = getattr(tool, "input_model", None)
        if not (isinstance(input_model, type) and issubclass(input_model, BaseModel)):
            raise TypeError(f"Tool '{tool.name}' must set input_model to a BaseModel subclass")
        if not isinstance(getattr(tool, "description", None), str) or not tool.description.strip():
            raise ValueError(f"Tool '{tool.name}' must have a non-empty description")
        self._tools[tool.name] = tool

    def get(self, name: str) -> EngineeringTool | None:
        return self._tools.get(name)

    def list_tools(self) -> list[EngineeringTool]:
        return [self._tools[name] for name in sorted(self._tools)]

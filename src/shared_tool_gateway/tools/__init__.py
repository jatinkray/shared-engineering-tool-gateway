"""Built-in simulated engineering tools."""

from typing import Any

from ..data_store import load_sample_data
from ..registry import ToolRegistry
from .documentation import SearchDocumentationTool
from .repository import GetRepositoryInfoTool
from .work_item import GetWorkItemTool


def build_default_registry(data: dict[str, Any] | None = None) -> ToolRegistry:
    """Create the default registry; tests may inject alternate sample data."""
    source = data if data is not None else load_sample_data()
    registry = ToolRegistry()
    registry.register(GetWorkItemTool(source))
    registry.register(GetRepositoryInfoTool(source))
    registry.register(SearchDocumentationTool(source))
    return registry


__all__ = ["build_default_registry"]

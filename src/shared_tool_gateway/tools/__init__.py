"""Built-in engineering tools: packaged sample data, or real Gitea and Meilisearch backends."""

from typing import Any

import httpx

from ..config import Settings
from ..data_store import load_sample_data
from ..registry import ToolRegistry
from .documentation import SearchDocumentationTool
from .gitea import GiteaRepositoryTool, GiteaWorkItemTool
from .meilisearch import MeiliDocumentationTool
from .repository import GetRepositoryInfoTool
from .work_item import GetWorkItemTool


def build_default_registry(
    data: dict[str, Any] | None = None, settings: Settings | None = None
) -> ToolRegistry:
    """Create the default registry.

    ``settings.tool_backend == "real"`` builds HTTP adapters; otherwise the tools serve sample data,
    and tests may inject alternate sample data with ``data``. Tool names and input schemas are the
    same for both backends.
    """
    registry = ToolRegistry()
    if settings is not None and settings.tool_backend == "real":
        for tool in _real_tools(settings):
            registry.register(tool)
        return registry
    source = data if data is not None else load_sample_data()
    registry.register(GetWorkItemTool(source))
    registry.register(GetRepositoryInfoTool(source))
    registry.register(SearchDocumentationTool(source))
    return registry


def _real_tools(settings: Settings) -> list[Any]:
    timeout = httpx.Timeout(settings.tool_http_timeout)
    gitea_headers = (
        {"Authorization": f"token {settings.gitea_token}"} if settings.gitea_token else {}
    )
    meili_headers = {"Authorization": f"Bearer {settings.meili_key}"} if settings.meili_key else {}
    # One client per backend: connection pooling across calls, explicit timeout on every request.
    gitea = httpx.Client(base_url=settings.gitea_url, headers=gitea_headers, timeout=timeout)
    meili = httpx.Client(base_url=settings.meili_url, headers=meili_headers, timeout=timeout)
    return [
        GiteaWorkItemTool(gitea, settings.gitea_org),
        GiteaRepositoryTool(gitea, settings.gitea_org),
        MeiliDocumentationTool(meili, settings.meili_index),
    ]


__all__ = ["build_default_registry"]

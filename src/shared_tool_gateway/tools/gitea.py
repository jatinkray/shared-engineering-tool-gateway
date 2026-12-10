"""Real-backend adapters over Gitea's REST API.

Work items are Gitea issues in one tracking repository, titled ``WI-1234: <title>``. The gateway
keeps its own ``WI-`` identifier so consumers see the same input schema whichever backend runs. A
label whose name is a known status (``To Do``, ``In Progress``, ``Done``) gives the status;
without one, an open issue is ``To Do`` and a closed issue is ``Done``.
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel

from ..registry import EngineeringTool, ResourceNotFoundError
from .repository import GetRepositoryInfoInput, GetRepositoryInfoTool
from .upstream import UpstreamError, get_json
from .work_item import GetWorkItemInput, GetWorkItemTool

STATUS_LABELS = ("To Do", "In Progress", "Done")
WORK_ITEM_REPO = "work-items"
_BRANCH_PAGE = 50
# Bounds the branch walk so a repository with huge branch counts cannot pin a worker.
_MAX_BRANCH_PAGES = 20


class GiteaWorkItemTool(EngineeringTool):
    name = GetWorkItemTool.name
    description = GetWorkItemTool.description
    input_model = GetWorkItemInput

    def __init__(self, client: httpx.Client, org: str) -> None:
        self._client = client
        self._issues = f"/api/v1/repos/{org}/{WORK_ITEM_REPO}/issues"

    def execute(self, data: BaseModel) -> dict[str, Any]:
        assert isinstance(data, GetWorkItemInput)
        prefix = f"{data.work_item_id}:"
        missing = f"Work item '{data.work_item_id}' was not found"
        issues = get_json(
            self._client,
            self._issues,
            not_found=missing,
            params={"q": data.work_item_id, "type": "issues", "state": "all", "limit": 10},
        )
        if not isinstance(issues, list):
            raise UpstreamError("upstream issue search did not return a list")
        # Search is a substring match, so WI-1001 also finds WI-10011; require the exact key.
        issue = next((i for i in issues if str(i.get("title", "")).startswith(prefix)), None)
        if issue is None:
            raise ResourceNotFoundError(missing)
        return {
            "id": data.work_item_id,
            "title": str(issue["title"])[len(prefix) :].strip(),
            "description": issue.get("body") or "",
            "status": _status(issue),
        }


def _status(issue: dict[str, Any]) -> str:
    names = {label.get("name") for label in issue.get("labels") or []}
    for status in STATUS_LABELS:
        if status in names:
            return status
    return "Done" if issue.get("state") == "closed" else "To Do"


class GiteaRepositoryTool(EngineeringTool):
    name = GetRepositoryInfoTool.name
    description = GetRepositoryInfoTool.description
    input_model = GetRepositoryInfoInput

    def __init__(self, client: httpx.Client, org: str) -> None:
        self._client = client
        self._org = org

    def execute(self, data: BaseModel) -> dict[str, Any]:
        assert isinstance(data, GetRepositoryInfoInput)
        base = f"/api/v1/repos/{self._org}/{data.repository_id}"
        missing = f"Repository '{data.repository_id}' was not found"
        repository = get_json(self._client, base, not_found=missing)
        branches: list[str] = []
        for page in range(1, _MAX_BRANCH_PAGES + 1):
            batch = get_json(
                self._client,
                f"{base}/branches",
                not_found=missing,
                params={"page": page, "limit": _BRANCH_PAGE},
            )
            if not isinstance(batch, list):
                raise UpstreamError("upstream branch list did not return a list")
            branches.extend(str(branch["name"]) for branch in batch)
            if len(batch) < _BRANCH_PAGE:
                break
        return {
            "id": data.repository_id,
            "name": repository.get("description") or repository.get("name") or data.repository_id,
            "default_branch": repository.get("default_branch") or "main",
            "branches": sorted(branches),
        }

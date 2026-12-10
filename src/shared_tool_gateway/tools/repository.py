"""Simulated repository metadata lookup."""

import copy
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..registry import EngineeringTool, ResourceNotFoundError


class GetRepositoryInfoInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    repository_id: str = Field(
        min_length=2,
        max_length=40,
        pattern=r"^[a-z][a-z0-9-]*$",
        description="Repository slug, e.g. payments-api",
    )


class GetRepositoryInfoTool(EngineeringTool):
    name = "get_repository_info"
    description = "Retrieve a repository's default branch and available branches."
    input_model = GetRepositoryInfoInput

    def __init__(self, data: dict[str, Any]) -> None:
        self._repositories = data["repositories"]

    def execute(self, data: BaseModel) -> dict[str, Any]:
        assert isinstance(data, GetRepositoryInfoInput)
        repository = self._repositories.get(data.repository_id)
        if repository is None:
            raise ResourceNotFoundError(f"Repository '{data.repository_id}' was not found")
        return copy.deepcopy(repository)

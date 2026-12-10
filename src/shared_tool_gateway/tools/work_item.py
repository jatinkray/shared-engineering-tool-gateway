"""Simulated work-item lookup."""

import copy
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..registry import EngineeringTool, ResourceNotFoundError


class GetWorkItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    work_item_id: str = Field(
        pattern=r"^WI-[0-9]{4}$", description="Work item identifier, e.g. WI-1001"
    )


class GetWorkItemTool(EngineeringTool):
    name = "get_work_item"
    description = "Retrieve the title, description, and status for a work item."
    input_model = GetWorkItemInput

    def __init__(self, data: dict[str, Any]) -> None:
        self._items = data["work_items"]

    def execute(self, data: BaseModel) -> dict[str, Any]:
        assert isinstance(data, GetWorkItemInput)
        item = self._items.get(data.work_item_id)
        if item is None:
            raise ResourceNotFoundError(f"Work item '{data.work_item_id}' was not found")
        return copy.deepcopy(item)

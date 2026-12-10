from __future__ import annotations

from pydantic import BaseModel

from shared_tool_gateway.registry import EngineeringTool, ToolRegistry


class ExampleInput(BaseModel):
    value: str


class ExampleTool(EngineeringTool):
    name = "example_tool"
    description = "A small test tool."
    input_model = ExampleInput

    def execute(self, data: BaseModel) -> dict:
        return {"value": data.value}


def test_registry_registers_and_retrieves_tools() -> None:
    registry = ToolRegistry()
    tool = ExampleTool()
    registry.register(tool)
    assert registry.get("example_tool") is tool
    assert registry.list_tools() == [tool]


def test_registry_rejects_duplicate_tool_names() -> None:
    registry = ToolRegistry()
    registry.register(ExampleTool())
    try:
        registry.register(ExampleTool())
    except ValueError as exc:
        assert "already registered" in str(exc)
    else:
        raise AssertionError("Expected duplicate registration to fail")

# Adding a tool

A new tool is added behind the existing gateway contract. The API routes do not need to change.

1. Create a module under `src/shared_tool_gateway/tools/`.
2. Define a Pydantic input model. Use `ConfigDict(extra="forbid")`, field constraints, and descriptions so the discovery schema is useful to consumers.
3. Implement `EngineeringTool` with a unique snake_case `name`, a clear `description`, an `input_model`, and an `execute()` method that returns JSON-serializable data.
4. Register the tool in `build_default_registry()` in `tools/__init__.py` (or replace the default registry factory in a deployment-specific composition root).
5. Add success, invalid-input, not-found, and execution-failure tests as appropriate. Not-found must be tested with `ResourceNotFoundError` (see below).
6. Update the sample data or adapter implementation and document any new output fields.

Example skeleton:

```python
from typing import Any
from pydantic import BaseModel, ConfigDict, Field
from shared_tool_gateway.registry import EngineeringTool


class MyToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    item_id: str = Field(min_length=1, max_length=64, description="Identifier to look up")


class MyTool(EngineeringTool):
    name = "my_tool"
    description = "Explain what this read-only tool does."
    input_model = MyToolInput

    def __init__(self, adapter: Any) -> None:
        self._adapter = adapter

    def execute(self, data: BaseModel) -> dict[str, Any]:
        # Translate the gateway's stable contract to the adapter's native interface.
        return self._adapter.lookup(data.item_id)
```

The input schema is generated from the Pydantic model. It appears automatically in `GET /v1/tools`, as an
MCP tool over `/mcp` and the stdio server, and in the MCP `tools/list` result. No adapter change is needed.
The gateway validates input before `execute()` is called. The tool implementation is responsible for
translating to its underlying service and returning a stable, JSON-serializable result.

**Not-found handling.** When the record does not exist, raise `ResourceNotFoundError` from
`shared_tool_gateway.registry`. The gateway maps only this exception to HTTP 404 `RESOURCE_NOT_FOUND`.
Any other exception, including `LookupError`, `KeyError`, and `IndexError`, becomes HTTP 502
`TOOL_EXECUTION_FAILED`. This keeps data bugs from looking like missing records.

New tools are traced and measured automatically. The gateway wraps every invocation in a `gateway.invoke` span, so no per-tool telemetry code is needed.

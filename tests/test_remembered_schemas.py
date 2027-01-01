"""tests/conftest.py builds each tool's schemas once per process. What it hands out has to be
what the MCP SDK would have made, or the rest of the suite tests something people never get."""

from typing import Annotated, Any

import pytest
from mcp.server.mcpserver.tools import base
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import UntitledJsonSchema
from pydantic import BaseModel, Field

from tests.test_tool_surface import full_app  # noqa: F401 (a fixture)


def _tool(annotation: Any, default: int = 1) -> Tool:
    def same_name(x=default) -> str:
        return str(x)

    same_name.__annotations__["x"] = annotation
    return Tool.from_function(same_name)


def test_every_tools_schemas_are_the_ones_the_sdk_makes(full_app) -> None:  # noqa: F811
    tools = full_app.state.mcp._tool_manager.list_tools()
    assert len(tools) > 60
    for tool in tools:
        skip = [tool.context_kwarg] if tool.context_kwarg else []
        fresh = base.func_metadata.__wrapped__(tool.fn, skip_names=skip)
        assert fresh.arg_model is not tool.fn_metadata.arg_model
        schema = BaseModel.model_json_schema.__func__(
            fresh.arg_model, by_alias=True, schema_generator=UntitledJsonSchema
        )
        schema.pop("title", None)
        assert tool.parameters == schema, tool.name
        assert tool.output_schema == fresh.output_schema, tool.name


@pytest.mark.parametrize(
    ("annotation", "default"),
    [
        (Annotated[int, Field(description="b")], 1),
        (Annotated[int, Field(description="a", le=7)], 1),
        (Annotated[int, Field(description="a", json_schema_extra={"maximum": 5})], 1),
        (Annotated[int, Field(description="a")], 2),
    ],
    ids=["description", "bound", "extra", "default"],
)
def test_a_tool_that_differs_in_one_setting_gets_its_own_schema(annotation, default) -> None:
    usual = _tool(Annotated[int, Field(description="a")])
    assert _tool(annotation, default).parameters != usual.parameters


def test_changing_one_tools_schema_changes_no_other() -> None:
    annotation = Annotated[int, Field(description="a")]
    changed = _tool(annotation)
    changed.parameters["properties"].clear()
    changed.output_schema["properties"].clear()
    again = _tool(annotation)
    assert again.parameters["properties"] and again.output_schema["properties"]

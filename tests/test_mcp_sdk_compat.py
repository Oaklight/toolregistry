"""SDK-object compatibility helpers (need the optional official SDK)."""

from types import SimpleNamespace

import pytest

from toolregistry._vendor.mcp import CallToolResult, ContentBlock, Tool
from toolregistry.integrations.mcp.integration import MCPTool, MCPToolWrapper
from toolregistry.integrations.mcp.sdk_compat import (
    normalize_result,
    normalize_tool,
)

sdk_types = pytest.importorskip("mcp.types")


def test_sdk_result_is_normalized_and_post_processed():
    sdk = sdk_types.CallToolResult(
        content=[
            sdk_types.TextContent(type="text", text="a"),
            sdk_types.ImageContent(type="image", data="xx", mimeType="image/png"),
        ]
    )
    assert isinstance(normalize_result(sdk), CallToolResult)
    out = MCPToolWrapper(None, "t", None)._post_process_result(sdk)
    assert out[0] == {"type": "text", "text": "a"}
    assert out[1]["source"]["media_type"] == "image/png"


def test_sdk_single_text_result_is_a_plain_string():
    sdk = sdk_types.CallToolResult(
        content=[sdk_types.TextContent(type="text", text="hi")]
    )
    assert MCPToolWrapper(None, "t", None)._post_process_result(sdk) == "hi"


def test_sdk_error_result_is_returned_unchanged():
    sdk = sdk_types.CallToolResult(content=[], isError=True)
    assert MCPToolWrapper(None, "t", None)._post_process_result(sdk) is sdk


def test_sdk_tool_builds_an_mcp_tool():
    sdk = sdk_types.Tool(
        name="echo",
        description="d",
        inputSchema={"type": "object", "properties": {"m": {"type": "string"}}},
    )
    assert isinstance(normalize_tool(sdk), Tool)
    tool = MCPTool.from_tool_json(
        sdk, connection=SimpleNamespace(transport="http://x/mcp")
    )
    assert tool.name == "echo"
    assert tool.callable.params == ["m"]


def test_round_trip_to_sdk_objects():
    from toolregistry.integrations.mcp.sdk_compat import to_sdk_result, to_sdk_tool

    tool = Tool(name="t", input_schema={"type": "object"})
    assert to_sdk_tool(tool).name == "t"
    res = CallToolResult(content=[ContentBlock(type="text", text="x")])
    assert to_sdk_result(res).content[0].text == "x"


def test_duck_typed_objects_pass_through():
    obj = object()
    assert normalize_result(obj) is obj
    assert normalize_tool(obj) is obj


def test_mocks_and_malformed_inputs_pass_through():
    from unittest.mock import MagicMock

    mock = MagicMock()
    assert normalize_result(mock) is mock
    assert normalize_tool(mock) is mock
    bad = {"content": "x"}
    assert normalize_result(bad) is bad
    nameless = {"inputSchema": {}}
    assert normalize_tool(nameless) is nameless

"""Optional conversion between vendored MCP objects and official SDK objects.

The MCP client always runs on the vendored zerodep module.  Code written
against the official ``mcp`` SDK (``mcp.types.Tool``, ``mcp.types.CallToolResult``)
can convert at the boundary with these helpers.  They need the SDK, which the
``mcp-sdk`` extra installs: ``pip install toolregistry[mcp-sdk]``.

The reverse direction (:func:`normalize_result`, :func:`normalize_tool`) needs
no SDK: it accepts an SDK object, a vendored object, or a wire-shape mapping.
"""

from __future__ import annotations

from typing import Any

from ..._vendor.mcp import CallToolResult, MCPProtocolError, Tool


#: Top-level packages that define official-SDK types (v1: ``mcp``; v2: ``mcp_types``).
_SDK_PACKAGES = ("mcp", "mcp_types")


def _require_sdk() -> Any:
    try:
        import mcp.types as sdk_types
    except ImportError as exc:  # pragma: no cover - exercised without the SDK
        raise ImportError(
            "The official MCP SDK is not installed. "
            "Install it with: pip install toolregistry[mcp-sdk]"
        ) from exc
    return sdk_types


def _wire(obj: Any) -> dict[str, Any]:
    """Return the camelCase wire mapping of an SDK, vendored or plain object."""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        return dump(by_alias=True, exclude_none=True, mode="json")
    raise TypeError(f"Cannot read an MCP object from {type(obj).__name__}")


def _is_convertible(obj: Any) -> bool:
    """Only mappings and official-SDK objects are converted.

    Anything else (mocks, test doubles, other duck-typed objects) passes
    through, even if it happens to define ``to_dict`` or ``model_dump``.
    """
    return isinstance(obj, dict) or type(obj).__module__.split(".")[0] in _SDK_PACKAGES


def normalize_tool(obj: Any) -> Tool:
    """Convert an SDK ``Tool`` or a mapping to a vendored ``Tool``.

    Vendored and duck-typed objects pass through unchanged."""
    if isinstance(obj, Tool) or not _is_convertible(obj):
        # Already vendored, or a duck-typed object with ``name``,
        # ``description`` and ``input_schema`` attributes: use it unchanged.
        return obj
    try:
        return Tool.from_dict(_wire(obj))
    except (MCPProtocolError, TypeError):
        return obj


def normalize_result(obj: Any) -> CallToolResult:
    """Convert an SDK ``CallToolResult`` or a mapping to a vendored one.

    Vendored and duck-typed objects pass through unchanged."""
    if isinstance(obj, CallToolResult) or not _is_convertible(obj):
        return obj
    try:
        return CallToolResult.from_dict(_wire(obj))
    except (MCPProtocolError, TypeError):
        return obj


def to_sdk_tool(tool: Tool) -> Any:
    """Convert a vendored ``Tool`` to ``mcp.types.Tool`` (needs the SDK)."""
    return _require_sdk().Tool.model_validate(normalize_tool(tool).to_dict())


def to_sdk_result(result: CallToolResult) -> Any:
    """Convert a vendored ``CallToolResult`` to ``mcp.types.CallToolResult`` (needs the SDK)."""
    return _require_sdk().CallToolResult.model_validate(
        normalize_result(result).to_dict()
    )


__all__ = [
    "normalize_result",
    "normalize_tool",
    "to_sdk_result",
    "to_sdk_tool",
]

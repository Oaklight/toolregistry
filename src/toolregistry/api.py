"""Stable consumer facade; core implementations must not import this module."""

from .tool_registry import ToolRegistry
from .executor import InlineBackend, ThreadBackend, ProcessPoolBackend
from .executor.async_runtime import AsyncRuntime
from .executor.engine import ExecutionEngine
from .permissions import PermissionPolicy
from .tools.tool import tool_metadata, copy_tool_metadata
from .tools.names import qualified_tool_name
from .executor.execution_log import ExecutionLog

__all__ = [
    "AsyncRuntime",
    "ExecutionEngine",
    "ExecutionLog",
    "InlineBackend",
    "PermissionPolicy",
    "ProcessPoolBackend",
    "ThreadBackend",
    "ToolRegistry",
    "copy_tool_metadata",
    "qualified_tool_name",
    "tool_metadata",
]

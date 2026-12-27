"""Stable consumer facade; core implementations must not import this module."""

from .tool_registry import ToolRegistry
from .executor import InlineBackend, ThreadBackend, ProcessPoolBackend
from .executor.async_runtime import AsyncRuntime
from .executor.engine import ExecutionEngine
from .permissions import PermissionPolicy
from .tools.tool import tool_metadata, copy_tool_metadata
from .tools.names import qualified_tool_name
from .executor.execution_log import ExecutionLog
from .environment import (
    DiscoveredTool,
    DiscoveryDiagnostic,
    DiscoveryError,
    DiscoveryResult,
    DistributionInfo,
    EnvironmentRegistrationError,
    build_discovery_payload,
    compute_source_id,
    compute_tool_id,
    discover,
    parse_discovery_payload,
    register_discovered_tools,
    select_tools,
)

__all__ = [
    "AsyncRuntime",
    "DiscoveredTool",
    "DiscoveryDiagnostic",
    "DiscoveryError",
    "DiscoveryResult",
    "DistributionInfo",
    "EnvironmentRegistrationError",
    "ExecutionEngine",
    "ExecutionLog",
    "InlineBackend",
    "PermissionPolicy",
    "ProcessPoolBackend",
    "ThreadBackend",
    "ToolRegistry",
    "build_discovery_payload",
    "compute_source_id",
    "compute_tool_id",
    "copy_tool_metadata",
    "discover",
    "parse_discovery_payload",
    "qualified_tool_name",
    "register_discovered_tools",
    "select_tools",
    "tool_metadata",
]

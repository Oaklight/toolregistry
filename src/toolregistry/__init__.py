from .executor.async_runtime import AsyncRuntime
from .tools.names import qualified_tool_name
from .executor.execution_log import (
    ExecutionLog,
    ExecutionLogEntry,
    ExecutionStatus,
)
from .errors import (
    VALIDATION_ERRORS,
    ErrorDetail,
    SchemaErrorDetail,
    SchemaValidationError,
    ValidationError,
)
from .events import (
    ChangeCallback,
    ChangeEvent,
    ChangeEventType,
    PostRegisterHook,
    RefreshResult,
)
from .tools.schema_diff import SchemaChangeKind
from .executor import (
    ExecutionContext,
    ProcessPoolBackend,
    ProgressReport,
    ThreadBackend,
)
from .permissions import (
    AsyncPermissionHandler,
    PermissionHandler,
    PermissionPolicy,
    PermissionRequest,
    PermissionResult,
    PermissionRule,
)
from .llm.discovery import (
    TOOL_CALL_DEFERRED_NAME,
    TOOL_DISCOVERY_NAME,
    ToolDiscoveryTool,
)
from .llm.tool_calls import ErrorResult, ResultList, ToolCallResult
from .tools.tool import Tool, ToolMetadata, ToolTag, copy_tool_metadata, tool_metadata
from .tool_registry import ToolRegistry
from .skills import (
    Skill,
    SkillError,
    SkillNotFoundError,
    SkillResource,
    SkillResourceError,
    SkillRoot,
    SkillStore,
    SkillToolMode,
    default_skill_roots,
)

__all__ = [
    "ErrorDetail",
    "ErrorResult",
    "ResultList",
    "ToolCallResult",
    "AsyncPermissionHandler",
    "AsyncRuntime",
    "ChangeCallback",
    "ChangeEvent",
    "RefreshResult",
    "ChangeEventType",
    "ExecutionContext",
    "ExecutionLog",
    "ExecutionLogEntry",
    "ExecutionStatus",
    "PermissionHandler",
    "PermissionPolicy",
    "PermissionRequest",
    "PermissionResult",
    "PermissionRule",
    "PostRegisterHook",
    "ProcessPoolBackend",
    "ProgressReport",
    "ThreadBackend",
    "Tool",
    "ToolMetadata",
    "ToolRegistry",
    "TOOL_CALL_DEFERRED_NAME",
    "TOOL_DISCOVERY_NAME",
    "ToolDiscoveryTool",
    "ToolTag",
    "tool_metadata",
    "copy_tool_metadata",
    "SchemaChangeKind",
    "SchemaErrorDetail",
    "SchemaValidationError",
    "Skill",
    "SkillError",
    "SkillNotFoundError",
    "SkillResource",
    "SkillResourceError",
    "SkillRoot",
    "SkillStore",
    "SkillToolMode",
    "VALIDATION_ERRORS",
    "qualified_tool_name",
    "ValidationError",
    "default_skill_roots",
]

__version__ = "0.22.0.dev5"


#: Names that moved to ``toolregistry_server.admin``.  Attribute access keeps
#: working for one release when ``toolregistry-server`` is installed.
_DEPRECATED_ADMIN_EXPORTS = frozenset(
    {
        "ADMIN_EXTENSION_API",
        "AdminContext",
        "AdminExtension",
        "AdminExtensionError",
        "AdminInfo",
        "AdminServer",
        "RequestMetrics",
        "SourceChange",
        "SourcePersistenceError",
        "SourcePersistenceHook",
        "TokenAuth",
    }
)


def __getattr__(name: str) -> object:
    """Serve deprecated admin names from ``toolregistry_server.admin``."""
    if name not in _DEPRECATED_ADMIN_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import warnings

    try:
        from toolregistry_server import admin as _admin
    except ImportError as exc:
        raise ImportError(
            f"toolregistry.{name} moved to toolregistry-server; "
            "install it with: pip install toolregistry-server"
        ) from exc
    warnings.warn(
        f"toolregistry.{name} moved to toolregistry_server.admin; "
        "import it from there instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return getattr(_admin, name)

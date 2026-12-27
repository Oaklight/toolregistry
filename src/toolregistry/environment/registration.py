"""Register target-environment callables into a Core registry.

Tools registered here carry an immutable source/tool snapshot and a callable
wrapper that routes execution through V1's environment worker boundary via
``ExecutionEngine``.  The host never imports the target module: modules,
schemas and callables are described by the target discovery payload only.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Callable, Sequence
from typing import Any

from ..executor._environment_context import attach_environment_context
from ..executor._types import CancelledError, ExecutionContext
from ..tools.metadata import ToolMetadata
from ..tools.names import normalize_tool_name
from ..tools.parameter_models import (
    _normalize_union_keywords,
    _simplify_nullable_schemas,
)
from ..tools.tool import Tool
from ..tools.wrapper import BaseToolWrapper
from .discovery import DiscoveredTool
from .identity import compute_source_id, compute_tool_id


class EnvironmentRegistrationError(ValueError):
    """Raised when environment tool registration input is invalid.

    Attributes:
        code: Stable machine-readable error code.
        path: Path segments locating the problem.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "environment_registration_error",
        path: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.path = tuple(str(part) for part in path)


def _split_host_context(
    kwargs: dict[str, Any],
) -> tuple[dict[str, Any], ExecutionContext | None]:
    """Remove a host ``_ctx`` argument; it never crosses to the target worker."""
    if "_ctx" not in kwargs:
        return kwargs, None
    context = kwargs.get("_ctx")
    clean = {k: v for k, v in kwargs.items() if k != "_ctx"}
    if isinstance(context, ExecutionContext):
        return clean, context
    return clean, None


class _EnvironmentToolCallable(BaseToolWrapper):
    """Tool callable that submits through the engine environment boundary.

    Accepts a host-side ``_ctx`` keyword (excluded from the published schema
    and positional parameter list); the context is bridged to the host-side
    environment handle and is never sent to the target interpreter.
    """

    def __init__(
        self,
        *,
        name: str,
        params: list[str],
        target: Any,
        engine: Any,
        submission: Callable[..., Any],
    ) -> None:
        super().__init__(name=name, params=params)
        self.environment_target = target
        self.environment_engine = engine
        self.environment_submission = submission
        self._accepts_ctx = True

    def call_sync(self, *args: Any, **kwargs: Any) -> Any:
        """Submit the call synchronously and wait for its result."""
        kwargs = self._process_args(*args, **kwargs)
        kwargs, context = _split_host_context(kwargs)
        if context is not None and context.cancelled:
            raise CancelledError("Execution was cancelled")
        handle = self.environment_engine._submit_environment(
            self.environment_target, kwargs
        )
        if context is not None:
            handle = attach_environment_context(handle, context)
        return handle.result()

    async def call_async(self, *args: Any, **kwargs: Any) -> Any:
        """Submit the call and await its result without blocking the loop."""
        kwargs = self._process_args(*args, **kwargs)
        kwargs, context = _split_host_context(kwargs)
        if context is not None and context.cancelled:
            raise CancelledError("Execution was cancelled")
        handle = self.environment_engine._submit_environment(
            self.environment_target, kwargs
        )
        if context is not None:
            handle = attach_environment_context(handle, context)
        return await handle.result_async()


def _create_target(**fields: Any) -> Any:
    """Create V1's ``EnvironmentTarget`` snapshot (overridable in tests)."""
    from ..executor._environment_worker import EnvironmentTarget

    return EnvironmentTarget(**fields)


def _normalize_parameters(parameters: dict[str, Any]) -> dict[str, Any]:
    normalized = _normalize_union_keywords(copy.deepcopy(parameters))
    _simplify_nullable_schemas(normalized)
    normalized = Tool._normalize_parameters(normalized)
    # The host-side ``_ctx`` bridge parameter is never part of the schema.
    properties = normalized.get("properties")
    if isinstance(properties, dict):
        properties.pop("_ctx", None)
    required = normalized.get("required")
    if isinstance(required, list):
        normalized["required"] = [name for name in required if name != "_ctx"]
    return normalized


def _require_binding_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EnvironmentRegistrationError(
            f"{field!r} must be a non-empty string",
            code="invalid_environment_binding",
            path=[field],
        )
    return value


def _validate_binding(
    *,
    environment_id: str,
    generation_id: str,
    interpreter: str,
    module: str,
) -> None:
    _require_binding_string(environment_id, "environment_id")
    _require_binding_string(generation_id, "generation_id")
    _require_binding_string(interpreter, "interpreter")
    if not os.path.isabs(interpreter):
        raise EnvironmentRegistrationError(
            f"interpreter path {interpreter!r} must be absolute",
            code="invalid_environment_binding",
            path=["interpreter"],
        )
    _require_binding_string(module, "module")


def _validate_engine(engine: Any) -> None:
    for attr in (
        "_register_environment_group",
        "_environment_submission_for",
        "_submit_environment",
    ):
        if not callable(getattr(engine, attr, None)):
            raise EnvironmentRegistrationError(
                f"engine does not provide the environment boundary ({attr})",
                code="invalid_environment_engine",
                path=["engine"],
            )


def _validated_tools(
    tools: Sequence[DiscoveredTool], *, namespace: str | None, sep: str
) -> list[tuple[DiscoveredTool, str]]:
    if isinstance(tools, (str, bytes)) or not isinstance(tools, Sequence):
        raise EnvironmentRegistrationError(
            "tools must be a sequence of DiscoveredTool",
            code="invalid_environment_tools",
            path=["tools"],
        )
    if not tools:
        raise EnvironmentRegistrationError(
            "at least one discovered tool is required",
            code="empty_selection",
            path=["tools"],
        )
    result: list[tuple[DiscoveredTool, str]] = []
    seen: dict[str, str] = {}
    for index, tool in enumerate(tools):
        path = ["tools", str(index)]
        if not isinstance(tool, DiscoveredTool):
            raise EnvironmentRegistrationError(
                "tools entries must be DiscoveredTool instances",
                code="invalid_environment_tools",
                path=path,
            )
        if not tool.supported:
            detail = "; ".join(f"{d.code}: {d.message}" for d in tool.errors)
            raise EnvironmentRegistrationError(
                f"callable {tool.name!r} has unsupported parts: {detail}",
                code="unsupported_callable",
                path=[*path, "diagnostics"],
            )
        base_name = normalize_tool_name(tool.name)
        if not base_name:
            raise EnvironmentRegistrationError(
                f"callable {tool.name!r} has an empty normalized tool name",
                code="invalid_tool_name",
                path=[*path, "name"],
            )
        qualified = f"{namespace}{sep}{base_name}" if namespace else base_name
        if qualified in seen:
            raise EnvironmentRegistrationError(
                f"tools {seen[qualified]!r} and {tool.name!r} both register "
                f"as {qualified!r}",
                code="duplicate_tool_name",
                path=[*path, "name"],
            )
        seen[qualified] = tool.name
        result.append((tool, base_name))
    return result


def _build_tool(
    *,
    descriptor: DiscoveredTool,
    base_name: str,
    schema: dict[str, Any],
    target: Any,
    submission: Callable[..., Any],
    engine: Any,
    registry: Any,
    namespace: str | None,
    allow_replace: bool,
) -> Tool:
    params = list(schema.get("properties", {}).keys())
    wrapper = _EnvironmentToolCallable(
        name=base_name,
        params=params,
        target=target,
        engine=engine,
        submission=submission,
    )
    extra: dict[str, Any] = {
        "environment_id": target.environment_id,
        "generation_id": target.generation_id,
        "interpreter": target.interpreter,
        "source_id": target.source_id,
        "module": target.module,
        "qualname": target.qualname,
        "tool_id": target.tool_id,
        "schema": copy.deepcopy(schema),
        "diagnostics": [d.to_dict() for d in descriptor.diagnostics],
    }
    if descriptor.output_schema is not None:
        extra["output_schema"] = copy.deepcopy(descriptor.output_schema)
    tool = Tool(
        name=base_name,
        description=descriptor.description,
        parameters=copy.deepcopy(schema),
        callable=wrapper,
        metadata=ToolMetadata(
            is_async=descriptor.is_async,
            source="environment",
            source_detail=(
                f"{target.source_id}@{target.environment_id}/"
                f"{target.generation_id}:{target.module}.{target.qualname}"
            ),
            natural_backend="inline",
            extra=extra,
        ),
        parameters_model=None,
        method_name=base_name,
    )
    registered = registry.register(
        tool,
        namespace=namespace or False,
        allow_replace=allow_replace,
    )
    # Attach routing hooks after the namespace copy; wrapper attributes remain
    # available even if a caller copies or re-qualifies the tool.
    object.__setattr__(registered, "_environment_target", target)
    object.__setattr__(registered, "_environment_submission", submission)
    return registered


def register_discovered_tools(
    registry: Any,
    engine: Any,
    tools: Sequence[DiscoveredTool],
    *,
    environment_id: str,
    generation_id: str,
    interpreter: str,
    module: str,
    qualname: str | None = None,
    selection: Sequence[str] | None = None,
    source_id: str | None = None,
    namespace: str | None = None,
    allow_replace: bool = False,
    max_workers: int = 1,
    expected_prefix: str | None = None,
    expected_python_version: str | None = None,
    required_capabilities: Sequence[str] = ("call",),
) -> tuple[Tool, ...]:
    """Register already-selected target callables into *registry*.

    Every tool receives an immutable ``EnvironmentTarget`` snapshot carrying
    ``environment_id``, ``generation_id``, absolute ``interpreter`` (venv
    symlinks preserved), ``source_id``, ``module``, ``qualname``, normalized
    ``schema`` and ``tool_id``.  The worker group is registered on *engine*
    before the registry is mutated.

    Args:
        registry: Core ``ToolRegistry`` receiving the tools.
        engine: ``ExecutionEngine`` with the environment boundary.
        tools: Selected, supported :class:`DiscoveredTool` descriptors.
        environment_id: Stable execution environment identifier.
        generation_id: Immutable generation identifier within the environment.
        interpreter: Absolute target interpreter path (symlinks preserved).
        module: Dotted target module name.
        qualname: Optional discovery target qualname for source identity.
        selection: Explicit selection for source identity; defaults to the
            supplied tool names when omitted and *source_id* is not given.
        source_id: Precomputed source identifier; computed when ``None``.
        namespace: Optional namespace prefix for registered tool names.
        allow_replace: Whether replacing an existing registry entry is
            explicitly acknowledged (requires inserting into registry).
        max_workers: Worker capacity hint forwarded to the engine group.
        expected_prefix: Expected target prefix from the worker handshake.
        expected_python_version: Expected Python version from the handshake.
        required_capabilities: Required worker capabilities.

    Returns:
        Registered ``Tool`` instances in input order.

    Raises:
        EnvironmentRegistrationError: For invalid binding, engine or tool
            inputs, or duplicate normalized names.
        DiscoveryError: Propagated engine errors are not wrapped here.
    """
    _validate_binding(
        environment_id=environment_id,
        generation_id=generation_id,
        interpreter=interpreter,
        module=module,
    )
    _validate_engine(engine)
    namespace_str = namespace if namespace else None
    if namespace_str is not None and not isinstance(namespace_str, str):
        raise EnvironmentRegistrationError(
            "namespace must be a string or None",
            code="invalid_environment_binding",
            path=["namespace"],
        )
    sep = str(getattr(registry, "name_sep", "-"))
    prepared = _validated_tools(tools, namespace=namespace_str, sep=sep)
    if source_id is None:
        effective_selection = (
            list(selection)
            if selection is not None
            else [tool.name for tool, _ in prepared]
        )
        source_id = compute_source_id(
            environment_id=environment_id,
            module=module,
            qualname=qualname,
            selection=effective_selection,
        )
    elif not isinstance(source_id, str) or not source_id:
        raise EnvironmentRegistrationError(
            "source_id must be a non-empty string",
            code="invalid_environment_binding",
            path=["source_id"],
        )

    # Build all targets and snapshots before mutating registry or engine.
    built_targets: list[
        tuple[DiscoveredTool, str, dict[str, Any], Any, Callable[..., Any]]
    ] = []
    for descriptor, base_name in prepared:
        schema = _normalize_parameters(descriptor.parameters)
        tool_id = compute_tool_id(source_id, descriptor.qualname)
        target = _create_target(
            environment_id=environment_id,
            generation_id=generation_id,
            interpreter=interpreter,
            source_id=source_id,
            module=module,
            qualname=descriptor.qualname,
            schema=copy.deepcopy(schema),
            tool_id=tool_id,
        )
        engine._register_environment_group(
            target,
            max_workers=max_workers,
            expected_prefix=expected_prefix,
            expected_python_version=expected_python_version,
            required_capabilities=tuple(required_capabilities),
        )
        submission = engine._environment_submission_for(target)
        built_targets.append((descriptor, base_name, schema, target, submission))

    registered: list[Tool] = []
    for descriptor, base_name, schema, target, submission in built_targets:
        registered.append(
            _build_tool(
                descriptor=descriptor,
                base_name=base_name,
                schema=schema,
                target=target,
                submission=submission,
                engine=engine,
                registry=registry,
                namespace=namespace_str,
                allow_replace=allow_replace,
            )
        )
    return tuple(registered)

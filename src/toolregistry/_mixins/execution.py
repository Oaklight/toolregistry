"""Single-tool invocation execution mixin for ToolRegistry."""

from __future__ import annotations

import json
import logging
import time
import traceback as tb_module
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ..events import ChangeEvent, ChangeEventType
from ..executor._execution_scope import (
    RecursivePtcError,
    activate_scope,
    current_scope,
    scoped_submit_fn,
)
from ..executor._environment_context import (
    attach_environment_context,
    cancelled_environment_handle,
)
from ..executor._helpers import make_submit_fn, should_inject_context
from ..executor._types import ExecutionContext
from ..llm.content_blocks import is_content_block_list
from ..llm.tool_calls import ErrorResult, ToolCallResult
from ..llm.truncation import (
    CHARS_PER_TOKEN,
    CONTENT_BLOCK_MARKER_RESERVE,
    truncate_result,
    truncation_notice,
)
from ..permissions import PermissionResult
from ..utils import encode_tool_result

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..executor import ExecutionBackend, ExecutionContext, ExecutionEngine
    from ..llm.truncation import ResultScope, ResultStore
    from ..tools.tool import Tool

logger = logging.getLogger(__name__)


def _tool_submit_fn(tool: Tool, *, use_async: bool = False) -> Callable[..., Any]:
    """Return the thunk a backend runs for *tool*.

    The thunk calls ``Tool.run`` (or ``Tool.arun``), which validates the
    arguments, and lets the backend inject an ``ExecutionContext`` when the
    tool declares ``_ctx``.
    """
    run = tool.arun if use_async else tool.run
    return make_submit_fn(run, should_inject_context(tool.callable))


def _environment_submission_for_tool(tool: Any, engine: Any) -> Any:
    """Resolve an environment submission callback from V2 binding attributes."""
    callable_obj = getattr(tool, "callable", None)
    target = getattr(tool, "_environment_target", None)
    if target is None:
        target = getattr(callable_obj, "environment_target", None)
    if target is not None:
        builder = getattr(engine, "_environment_submission_for", None)
        if builder is not None:
            return builder(target)
    submission = getattr(tool, "_environment_submission", None)
    if submission is None:
        submission = getattr(callable_obj, "environment_submission", None)
    if callable(submission):
        return submission
    return None


def _bind_environment_scope(environment: Any, tool_name: str) -> Any:
    """Add PTC scope/value semantics to an environment submission callback."""
    from ..runtimes._ptc_values import bind_environment_submission

    return bind_environment_submission(environment, tool_name)


def _note_scope_timeout(call_scope: Any, tool_name: str, exc: Exception) -> None:
    """Record the leaf tool that was in flight when a scope deadline fired."""
    if call_scope is None:
        return
    reason = call_scope.cancel_reason
    deadline_reason = reason in (
        "execution deadline exceeded",
        "PTC execution timed out",
    )
    deadline_expired = (
        isinstance(exc, TimeoutError)
        and call_scope.deadline is not None
        and time.monotonic() >= call_scope.deadline - 0.05
    )
    if deadline_reason or deadline_expired:
        call_scope.note_timeout_call(tool_name)


def _prepare_nested_call(
    backend: Any,
    process_backend: Any,
    submit_fn: Any,
    clean_kwargs: dict[str, Any],
    call_scope: Any,
) -> tuple[Any, dict[str, Any], ExecutionContext | None]:
    """Add nested context injection and scope wrapping for host backends."""
    if (
        call_scope is None
        or backend is process_backend
        or getattr(submit_fn, "_environment_submission", None) is not None
        or getattr(submit_fn, "_resident_submission", None) is not None
    ):
        return submit_fn, clean_kwargs, None
    call_context: ExecutionContext | None = None
    if getattr(submit_fn, "_accepts_ctx", False):
        call_context = ExecutionContext()
        call_scope.register_context(call_context)
        clean_kwargs = {**clean_kwargs, "_ctx": call_context}
    return scoped_submit_fn(submit_fn, call_scope), clean_kwargs, call_context


def _with_environment_context(
    submit_fn: Callable[..., Any],
    context: ExecutionContext | None,
) -> Callable[..., Any]:
    """Bridge a caller context to an environment submission in the host only.

    The ExecutionContext never enters the environment argument payload; the
    returned environment handle forwards progress and cancellation.  Embedded
    submissions are returned unchanged.  Inside an active PTC scope the scope
    already owns cancellation/deadline propagation, so no duplicate bridge is
    installed.
    """
    if context is None:
        return submit_fn
    submission = getattr(submit_fn, "_environment_submission", None)
    if submission is None or current_scope() is not None:
        return submit_fn

    def bound_environment(kwargs: dict[str, Any], **options: Any) -> Any:
        clean = kwargs
        if "_ctx" in kwargs:
            clean = {k: v for k, v in kwargs.items() if k != "_ctx"}
        if context.cancelled:
            return cancelled_environment_handle(options.get("execution_id"))
        handle = submission(clean, **options)
        return attach_environment_context(handle, context)

    def proxy(_ctx: ExecutionContext | None = None, **kwargs: Any) -> Any:
        return submit_fn(_ctx=_ctx, **kwargs)

    marker = getattr(submit_fn, "_accepts_ctx", None)
    if marker is not None:
        setattr(proxy, "_accepts_ctx", bool(marker))
    setattr(proxy, "_environment_submission", bound_environment)
    return proxy


def _with_context(
    submit_fn: Callable[..., Any],
    kwargs: dict[str, Any],
    backend: Any,
    process_backend: Any,
    context: ExecutionContext | None,
) -> dict[str, Any]:
    """Add a caller-supplied context to *kwargs* when the tool can use it.

    The process backend is skipped: a context holds a ``threading.Event``
    and cannot cross the process boundary.
    """
    if (
        context is None
        or backend is process_backend
        or getattr(submit_fn, "_environment_submission", None) is not None
        or not getattr(submit_fn, "_accepts_ctx", False)
    ):
        return kwargs
    return {**kwargs, "_ctx": context}


@dataclass(frozen=True)
class _ToolError:
    """Internal sentinel for structured error propagation.

    Used by ``_collect_handle_result`` and ``_submit_tool_call`` to carry
    exception metadata through the execution pipeline without relying on
    string-prefix detection.
    """

    message: str
    exception_type: str | None = None
    traceback_str: str | None = None
    is_timeout: bool = False

    def format(self) -> str:
        """Return the ``"ExceptionType: message"`` string (or bare message)."""
        prefix = f"{self.exception_type}: " if self.exception_type else ""
        return f"{prefix}{self.message}"

    def to_error_result(self, tool_call: Any) -> ErrorResult:
        """Convert to a public ErrorResult."""
        return ErrorResult(
            id=tool_call.id,
            name=tool_call.name,
            message=self.format(),
        )


class ExecutionMixin:
    """Mixin providing single-tool invocation and result finalization."""

    if TYPE_CHECKING:
        _resident_bindings: dict[int, tuple[Any, str, str]]
        _engine: ExecutionEngine
        _thread_backend: ExecutionBackend
        _process_backend: ExecutionBackend
        _inline_backend: ExecutionBackend
        _builtin_read_result_tool: Tool | None
        _result_store: ResultStore | None
        _persist_large_results: bool
        _default_max_result_size: int | None
        _default_max_result_tokens: int | None
        _tools: dict[str, Tool]

        def get_tool(self, tool_name: str) -> Tool | None: ...

        def is_enabled(self, tool_name: str) -> bool: ...

        def get_disable_reason(self, tool_name: str) -> str | None: ...

        def _resolve_permission(
            self, tool: Tool, parameters: dict[str, Any]
        ) -> PermissionResult: ...

        async def _aresolve_permission(
            self, tool: Tool, parameters: dict[str, Any]
        ) -> PermissionResult: ...

        def _log_entry(
            self,
            tool_name: str,
            status: Any,
            duration_ms: float,
            arguments: dict,
            *,
            result: str | None = None,
            error: str | None = None,
            exception_type: str | None = None,
            traceback: str | None = None,
            invocation_id: str | None = None,
            warnings: tuple[str, ...] = (),
        ) -> None: ...

        def _collect_handle_result(
            self, handle: Any, tool_name: str
        ) -> str | list | _ToolError: ...

        def _current_result_scope(self) -> ResultScope | None: ...

        def _builtin_read_result_submission(
            self, tool_obj: Tool
        ) -> tuple[Any, Callable[..., Any]]: ...

        def _emit_change(self, event: ChangeEvent) -> None: ...

    # ============== Execution helpers (shared by invoke + execute_tool_calls) ==

    @staticmethod
    def _clean_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
        """Drop the synthetic ``toolcall_reason`` key before execution."""
        return {k: v for k, v in kwargs.items() if k != "toolcall_reason"}

    def _bind_resident_group(self, group_id: str, names: list[str]) -> None:
        """Bind a fixed snapshot of registered tools to a resident group."""
        tools = {}
        for name in names:
            tool = self.get_tool(name)
            if tool is None:
                raise KeyError(name)
            if getattr(tool.metadata, "natural_backend", None) == "inline":
                raise ValueError(f"Inline tool cannot be resident: {name}")
            tools[name] = tool
        self._engine._register_worker_group(
            group_id, {name: _tool_submit_fn(tool) for name, tool in tools.items()}
        )
        for name, tool in tools.items():
            self._resident_bindings[id(tool)] = (tool, group_id, name)

    def _unbind_resident_group(self, group_id: str, *, wait: bool = True) -> None:
        self._engine._remove_worker_group(group_id, wait=wait)
        for key, binding in list(self._resident_bindings.items()):
            if binding[1] == group_id:
                del self._resident_bindings[key]

    def _submission_for(
        self, tool: Tool, *, use_async: bool = False
    ) -> Callable[..., Any]:
        fn = _tool_submit_fn(tool, use_async=use_async)
        environment = _environment_submission_for_tool(tool, self._engine)
        if environment is not None:
            tool_name = getattr(tool, "name", "tool")
            setattr(
                fn,
                "_environment_submission",
                _bind_environment_scope(environment, tool_name),
            )
            return fn
        binding = getattr(self, "_resident_bindings", {}).get(id(tool))
        if binding is not None and binding[0] is tool:
            group, tool_id = binding[1:]
            setattr(
                fn,
                "_resident_submission",
                lambda kwargs, **options: self._engine._submit_registered(
                    group, tool_id, kwargs, **options
                ),
            )
        return fn

    def _resolve_backend(
        self,
        tool: Tool | None,
        execution_mode: str | None = None,
        default: str = "inline",
        async_caller: bool = False,
    ) -> ExecutionBackend:
        """Delegate routing to the shared execution engine."""
        metadata = getattr(tool, "metadata", None)
        natural = getattr(metadata, "natural_backend", None) if metadata else None
        return self._engine._resolve_backend(
            natural,
            execution_mode,
            default,
            async_caller,
            native_async=bool(tool is not None and tool.is_async),
        )

    def _check_tool_access(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        invocation_id: str | None = None,
    ) -> Tool:
        """Check that a tool exists, is enabled, and passes permission.

        This is the single callsite for access control — both
        :meth:`invoke` and :meth:`execute_tool_calls` use it.

        Args:
            tool_name: Name of the registered tool.
            kwargs: Arguments (used for permission evaluation).
            invocation_id: Invocation ID for log entries.

        Returns:
            The :class:`Tool` object if access is granted.

        Raises:
            KeyError: If the tool is not registered.
            RuntimeError: If the tool is disabled.
            PermissionError: If denied by permission policy.
        """
        from ..executor.execution_log import ExecutionStatus

        tool_obj = self.get_tool(tool_name)
        if tool_obj is None:
            raise KeyError(f"Tool '{tool_name}' is not registered")

        if not self.is_enabled(tool_name):
            reason = self.get_disable_reason(tool_name) or "Tool is disabled"
            self._log_entry(
                tool_name,
                ExecutionStatus.DISABLED,
                0.0,
                kwargs,
                error=reason,
                invocation_id=invocation_id,
            )
            raise RuntimeError(f"Tool '{tool_name}' is disabled: {reason}")

        decision = self._resolve_permission(tool_obj, kwargs)
        if decision == PermissionResult.DENY:
            self._log_entry(
                tool_name,
                ExecutionStatus.ERROR,
                0.0,
                kwargs,
                error="Denied by permission policy",
                invocation_id=invocation_id,
            )
            raise PermissionError(f"Tool '{tool_name}' denied by permission policy")

        scope = current_scope()
        if scope is not None and scope.in_ptc:
            from ..runtimes._ptc_controller import PTC_TOOL_NAME

            if tool_name == PTC_TOOL_NAME:
                raise RecursivePtcError(
                    "Recursive PTC call rejected before enqueue: execution "
                    f"{scope.execution_id!r} (ancestry {list(scope.ancestry)!r}) "
                    "is already running PTC"
                )

        return tool_obj

    def _log_tool_result(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        *,
        result: Any = None,
        error: _ToolError | Exception | None = None,
        duration_ms: float = 0.0,
        invocation_id: str | None = None,
        warnings: tuple[str, ...] = (),
    ) -> None:
        """Log a tool execution result and emit error events.

        This is the single callsite for result logging — both
        :meth:`invoke` and :meth:`execute_tool_calls` use it.

        Args:
            tool_name: Name of the executed tool.
            kwargs: Arguments passed to the tool.
            result: Return value on success.
            error: A :class:`_ToolError` or :class:`Exception` on failure.
            duration_ms: Execution duration in milliseconds.
            invocation_id: Invocation ID for log grouping.
            warnings: Warning messages captured during execution.
        """
        from ..executor.execution_log import ExecutionStatus

        if error is not None:
            if isinstance(error, _ToolError):
                status = (
                    ExecutionStatus.TIMEOUT
                    if error.is_timeout
                    else ExecutionStatus.ERROR
                )
                self._log_entry(
                    tool_name,
                    status,
                    duration_ms,
                    kwargs,
                    error=error.message,
                    exception_type=error.exception_type,
                    traceback=error.traceback_str,
                    invocation_id=invocation_id,
                    warnings=warnings,
                )
            else:
                self._log_entry(
                    tool_name,
                    ExecutionStatus.ERROR,
                    duration_ms,
                    kwargs,
                    error=str(error),
                    exception_type=type(error).__qualname__,
                    traceback=tb_module.format_exc(),
                    invocation_id=invocation_id,
                    warnings=warnings,
                )
            exc_type = (
                error.exception_type
                if isinstance(error, _ToolError)
                else type(error).__qualname__
            )
            self._emit_change(
                ChangeEvent(
                    event_type=ChangeEventType.TOOL_ERROR,
                    tool_name=tool_name,
                    reason=str(error),
                    metadata={
                        "exception_type": exc_type,
                        "arguments": kwargs,
                    },
                )
            )
        else:
            self._log_entry(
                tool_name,
                ExecutionStatus.SUCCESS,
                duration_ms,
                kwargs,
                result=str(result) if result is not None else None,
                invocation_id=invocation_id,
                warnings=warnings,
            )

    # ============== Execution ==============
    def _prepare_call(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        invocation_id: str | None,
    ) -> Any | _ToolError:
        """Run access control for a single call.

        Returns the :class:`Tool` when access is granted, or a
        :class:`_ToolError` when the tool is missing, disabled, or denied
        — so callers can produce an ``ErrorResult`` instead of raising.
        """
        try:
            return self._check_tool_access(tool_name, kwargs, invocation_id)
        except (KeyError, RuntimeError, PermissionError) as exc:
            return _ToolError(
                message=str(exc),
                exception_type=type(exc).__qualname__,
            )

    def _invoke_raw(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        *,
        invocation_id: str | None = None,
        execution_mode: Literal["thread", "process"] | None = None,
    ) -> Any:
        """Execute a single tool and return the **raw** result.

        Internal variant of :meth:`invoke` that runs the same pipeline
        (permission check, backend seam, logging) but returns the tool's
        raw Python value and **raises** on failure — instead of wrapping
        into a ``Result``.

        Used by PTC, whose LLM-authored code composes tool outputs
        naturally (e.g. ``s = add(a=1, b=2) + tax``) and therefore needs
        real Python values, not finalized strings.

        When called inside a PTC execution scope, the nested call derives a
        child scope so routing carries ancestry, the remaining deadline,
        cancellation and host-side handle retention.  Authorization and
        logging remain on this host-side path.

        Raises:
            KeyError / RuntimeError / PermissionError: On access failure.
            Exception: Any exception raised by the tool itself.
        """
        from ..utils import generate_invocation_id

        if invocation_id is None:
            invocation_id = generate_invocation_id("sig")

        # Access control raises here (raw path), matching legacy invoke().
        tool_obj = self._check_tool_access(tool_name, kwargs, invocation_id)
        scope = current_scope()
        if tool_obj is self._builtin_read_result_tool:
            backend, submit_fn = self._builtin_read_result_submission(tool_obj)
        else:
            backend = self._resolve_backend(tool_obj, execution_mode)
            submit_fn = self._submission_for(
                tool_obj, use_async=backend is self._engine._async_backend
            )
        clean_kwargs = self._clean_kwargs(kwargs)
        per_call_timeout = tool_obj.metadata.timeout if tool_obj.metadata else None

        call_scope = None
        call_context: ExecutionContext | None = None
        if scope is not None:
            call_deadline = (
                time.monotonic() + per_call_timeout
                if per_call_timeout is not None
                else None
            )
            call_scope = scope.child_for_call(tool_name, deadline=call_deadline)
            call_scope.begin_call(tool_name)

        from ..executor.execution_log import warning_collector

        start = time.perf_counter()
        try:
            with warning_collector("toolregistry") as wc:
                try:
                    with activate_scope(call_scope):
                        if call_scope is not None:
                            call_scope.raise_if_unavailable()
                            effective_timeout = call_scope.remaining_timeout()
                        else:
                            effective_timeout = per_call_timeout
                        submit_fn, clean_kwargs, call_context = _prepare_nested_call(
                            backend,
                            self._process_backend,
                            submit_fn,
                            clean_kwargs,
                            call_scope,
                        )
                        handle = backend.submit(
                            submit_fn,
                            clean_kwargs,
                            execution_id=invocation_id,
                            timeout=effective_timeout,
                        )
                        result = handle.result()
                except Exception as exc:
                    _note_scope_timeout(call_scope, tool_name, exc)
                    captured = tuple(wc.messages)
                    duration_ms = (time.perf_counter() - start) * 1000
                    self._log_tool_result(
                        tool_name,
                        kwargs,
                        error=exc,
                        duration_ms=duration_ms,
                        invocation_id=invocation_id,
                        warnings=captured,
                    )
                    raise
            captured = tuple(wc.messages)
            duration_ms = (time.perf_counter() - start) * 1000
            self._log_tool_result(
                tool_name,
                kwargs,
                result=result,
                duration_ms=duration_ms,
                invocation_id=invocation_id,
                warnings=captured,
            )
            return result
        finally:
            if call_context is not None and call_scope is not None:
                call_scope.unregister_context(call_context)
            if call_scope is not None:
                call_scope.end_call(tool_name)

    def invoke(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        *,
        invocation_id: str | None = None,
        execution_mode: Literal["thread", "process"] | None = None,
        context: ExecutionContext | None = None,
    ) -> ToolCallResult | ErrorResult:
        """Execute a single tool and return a structured result.

        Canonical single-tool entry point.  Runs the full pipeline
        (permissions, execution via the resolved backend, logging) and
        returns a :class:`ToolCallResult` on success or an
        :class:`ErrorResult` on any failure — including access-control
        failures (missing/disabled/denied).  **Never raises** for those
        conditions, mirroring :meth:`execute_tool_calls`.

        Args:
            tool_name: Name of the registered tool.
            kwargs: Keyword arguments to pass to the tool.
            invocation_id: Optional ID to group related calls.  If
                ``None``, a ``tr_sig_`` ID is auto-generated and used as
                the result ``id``.
            execution_mode: Optional backend override
                (``"thread"``/``"process"``).  Defaults to the tool's
                natural backend (inline for most single calls).
            context: Optional :class:`~toolregistry.ExecutionContext` the
                caller created.  A tool that declares ``_ctx`` receives it,
                so the caller can add progress listeners before the call
                starts and request cancellation while it runs.  Ignored by
                tools without ``_ctx`` and by the process backend.

        Returns:
            ``ToolCallResult`` on success, ``ErrorResult`` on failure.
        """
        from ..utils import generate_invocation_id

        if invocation_id is None:
            invocation_id = generate_invocation_id("sig")

        prepared = self._prepare_call(tool_name, kwargs, invocation_id)
        if isinstance(prepared, _ToolError):
            return ErrorResult(
                id=invocation_id,
                name=tool_name,
                message=prepared.format(),
            )

        tool_obj = prepared
        if tool_obj is self._builtin_read_result_tool:
            backend, submit_fn = self._builtin_read_result_submission(tool_obj)
        else:
            backend = self._resolve_backend(tool_obj, execution_mode)
            # Submit tool_obj.run so the sync path is forced regardless of
            # any ambient event loop (BaseToolWrapper.__call__ would
            # auto-select async based on a running loop).
            submit_fn = self._submission_for(
                tool_obj, use_async=backend is self._engine._async_backend
            )
        clean_kwargs = self._clean_kwargs(kwargs)
        clean_kwargs = _with_context(
            submit_fn, clean_kwargs, backend, self._process_backend, context
        )
        submit_fn = _with_environment_context(submit_fn, context)
        per_call_timeout = tool_obj.metadata.timeout if tool_obj.metadata else None

        from ..executor.execution_log import warning_collector

        start = time.perf_counter()
        # The backend calls fn(**kwargs), so the thunk collects them back
        # into the dict run() expects.
        with warning_collector("toolregistry") as wc:
            handle = backend.submit(
                submit_fn,
                clean_kwargs,
                execution_id=invocation_id,
                timeout=per_call_timeout,
            )
            outcome = self._collect_handle_result(handle, tool_name)
        captured = tuple(wc.messages)
        duration_ms = (time.perf_counter() - start) * 1000

        if isinstance(outcome, _ToolError):
            self._log_tool_result(
                tool_name,
                kwargs,
                error=outcome,
                duration_ms=duration_ms,
                invocation_id=invocation_id,
                warnings=captured,
            )
            return ErrorResult(
                id=invocation_id,
                name=tool_name,
                message=outcome.format(),
            )

        self._log_tool_result(
            tool_name,
            kwargs,
            result=outcome,
            duration_ms=duration_ms,
            invocation_id=invocation_id,
            warnings=captured,
        )
        return ToolCallResult(id=invocation_id, name=tool_name, result=outcome)

    async def _acheck_tool_access(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        invocation_id: str | None = None,
    ) -> Tool:
        """Async access control using :meth:`_aresolve_permission`.

        Mirrors :meth:`_check_tool_access` but awaits async permission
        handlers natively instead of bridging through a thread pool.

        Returns the :class:`Tool` on success; raises ``KeyError`` /
        ``RuntimeError`` / ``PermissionError`` on failure.
        """
        from ..executor.execution_log import ExecutionStatus

        tool_obj = self.get_tool(tool_name)
        if tool_obj is None:
            raise KeyError(f"Tool '{tool_name}' is not registered")

        if not self.is_enabled(tool_name):
            reason = self.get_disable_reason(tool_name) or "Tool is disabled"
            self._log_entry(
                tool_name,
                ExecutionStatus.DISABLED,
                0.0,
                kwargs,
                error=reason,
                invocation_id=invocation_id,
            )
            raise RuntimeError(f"Tool '{tool_name}' is disabled: {reason}")

        decision = await self._aresolve_permission(tool_obj, kwargs)
        if decision == PermissionResult.DENY:
            self._log_entry(
                tool_name,
                ExecutionStatus.ERROR,
                0.0,
                kwargs,
                error="Denied by permission policy",
                invocation_id=invocation_id,
            )
            raise PermissionError(f"Tool '{tool_name}' denied by permission policy")

        return tool_obj

    async def _aprepare_call(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        invocation_id: str | None,
    ) -> Any | _ToolError:
        """Async access control returning ``Tool`` or ``_ToolError``."""
        try:
            return await self._acheck_tool_access(tool_name, kwargs, invocation_id)
        except (KeyError, RuntimeError, PermissionError) as exc:
            return _ToolError(
                message=str(exc),
                exception_type=type(exc).__qualname__,
            )

    async def ainvoke(
        self,
        tool_name: str,
        kwargs: dict[str, Any],
        *,
        invocation_id: str | None = None,
        execution_mode: Literal["thread", "process"] | None = None,
        context: ExecutionContext | None = None,
    ) -> ToolCallResult | ErrorResult:
        """Async counterpart to :meth:`invoke`.

        For inline-resolved tools (the default, including MCP/OpenAPI),
        awaits ``tool.arun()`` directly on the caller's loop — the tool's
        async transport stays on the running loop without blocking it.
        For thread/process backends, submits and awaits
        ``handle.result_async()``.

        Returns a :class:`ToolCallResult` on success or an
        :class:`ErrorResult` on any failure.  **Never raises** for
        access-control failures.

        Args:
            tool_name: Name of the registered tool.
            kwargs: Keyword arguments to pass to the tool.
            invocation_id: Optional grouping ID; auto-generated
                (``tr_sig_``) when ``None`` and used as the result ``id``.
            execution_mode: Optional backend override.
            context: Optional caller-owned execution context; see
                :meth:`invoke`.

        Returns:
            ``ToolCallResult`` on success, ``ErrorResult`` on failure.
        """
        from ..utils import generate_invocation_id

        if invocation_id is None:
            invocation_id = generate_invocation_id("sig")

        prepared = await self._aprepare_call(tool_name, kwargs, invocation_id)
        if isinstance(prepared, _ToolError):
            return ErrorResult(
                id=invocation_id,
                name=tool_name,
                message=prepared.format(),
            )

        tool_obj = prepared
        if tool_obj is self._builtin_read_result_tool:
            backend, submit_fn = self._builtin_read_result_submission(tool_obj)
        else:
            backend = self._resolve_backend(tool_obj, execution_mode, async_caller=True)
            # Inline backend: pass tool.arun so result_async() can await the
            # coroutine natively on the caller's loop.  Pool backends: pass
            # tool.run (sync) for execution in the worker thread/process.
            if (
                backend is self._inline_backend
                or backend is self._engine._async_backend
            ):
                submit_fn = self._submission_for(tool_obj, use_async=True)
            else:
                submit_fn = self._submission_for(
                    tool_obj, use_async=backend is self._engine._async_backend
                )
        clean_kwargs = self._clean_kwargs(kwargs)
        clean_kwargs = _with_context(
            submit_fn, clean_kwargs, backend, self._process_backend, context
        )
        submit_fn = _with_environment_context(submit_fn, context)
        per_call_timeout = tool_obj.metadata.timeout if tool_obj.metadata else None

        from ..executor.execution_log import warning_collector

        start = time.perf_counter()
        outcome: Any
        with warning_collector("toolregistry") as wc:
            try:
                handle = backend.submit(
                    submit_fn,
                    clean_kwargs,
                    execution_id=invocation_id,
                    timeout=per_call_timeout,
                )
                raw = await handle.result_async()
                outcome = self._finalize_result(raw, tool_name)
            except TimeoutError:
                outcome = _ToolError(
                    message=f"Error: Tool '{tool_name}' timed out",
                    exception_type="TimeoutError",
                    is_timeout=True,
                )
            except Exception as exc:
                outcome = _ToolError(
                    message=f"Error executing {tool_name}: {exc!s}",
                    exception_type=type(exc).__qualname__,
                    traceback_str=tb_module.format_exc(),
                )
        captured = tuple(wc.messages)
        duration_ms = (time.perf_counter() - start) * 1000

        if isinstance(outcome, _ToolError):
            self._log_tool_result(
                tool_name,
                kwargs,
                error=outcome,
                duration_ms=duration_ms,
                invocation_id=invocation_id,
                warnings=captured,
            )
            return ErrorResult(
                id=invocation_id,
                name=tool_name,
                message=outcome.format(),
            )

        self._log_tool_result(
            tool_name,
            kwargs,
            result=outcome,
            duration_ms=duration_ms,
            invocation_id=invocation_id,
            warnings=captured,
        )
        return ToolCallResult(id=invocation_id, name=tool_name, result=outcome)

    def _finalize_result(self, result: Any, tool_name: str) -> str | list:
        """Convert a raw tool result to a string or content block list.

        Multimodal results (lists of content blocks with ``"type"`` keys)
        are preserved as-is so that downstream formatters can handle them
        per API format.  All other results are serialized to strings.

        Args:
            result: Raw result from tool execution.
            tool_name: Name of the tool (used to look up ``max_result_size``).

        Returns:
            The result as a string (possibly truncated), or a
            ``list[ContentBlock]`` for multimodal results.
        """
        # Preserve multimodal content block lists
        if is_content_block_list(result):
            # Truncate only text blocks if a result budget is set
            max_size = self._result_char_budget(tool_name)
            if max_size is not None:
                result = self._truncate_content_blocks(result, max_size, tool_name)
            return result

        # Serialize to string.  Values with no JSON projection raise a
        # TypeError naming the tool and the offending type rather than
        # silently degrading to an unparseable ``repr`` string.
        result_str = encode_tool_result(result, tool_name=tool_name)

        # Determine effective max size
        max_size = self._result_char_budget(tool_name)

        if max_size is not None:
            scope = (
                self._current_result_scope() if self._persist_large_results else None
            )
            tr = truncate_result(
                result_str,
                max_size,
                tool_name=tool_name,
                persist=self._persist_large_results,
                store=self._result_store,
                scope=scope,
            )
            if tr.truncated:
                logger.info(
                    "truncated result for %s: %d -> %d chars",
                    tool_name,
                    tr.original_size,
                    len(tr.content),
                )
            return str(tr)
        return result_str

    def _result_char_budget(self, tool_name: str) -> int | None:
        """Return the effective character budget for *tool_name*.

        A tool-level ``max_result_size`` or ``max_result_tokens`` overrides
        the registry default for that field.  The token limit is converted
        with :data:`~toolregistry.llm.truncation.CHARS_PER_TOKEN`; when both
        a character and a token limit apply, the smaller one wins.

        Args:
            tool_name: Name of the tool being finalized.

        Returns:
            The character budget, or ``None`` when no limit applies.
        """
        # Tool-level limits are keyed by the registered name.  A tool run
        # under an alias that is not in ``_tools`` uses the registry default.
        tool_obj = self._tools.get(tool_name)
        limits: list[int] = []

        max_size = None
        if tool_obj is not None and tool_obj.metadata.max_result_size is not None:
            max_size = tool_obj.metadata.max_result_size
        elif self._default_max_result_size is not None:
            max_size = self._default_max_result_size
        if max_size is not None:
            limits.append(max_size)

        max_tokens = None
        if tool_obj is not None and tool_obj.metadata.max_result_tokens is not None:
            max_tokens = tool_obj.metadata.max_result_tokens
        elif self._default_max_result_tokens is not None:
            max_tokens = self._default_max_result_tokens
        if max_tokens is not None:
            limits.append(max_tokens * CHARS_PER_TOKEN)

        return min(limits) if limits else None

    def _truncate_content_blocks(
        self, blocks: list, max_size: int, tool_name: str
    ) -> list:
        """Truncate text blocks within a content block list.

        Image blocks are left untouched.  Text blocks are truncated
        proportionally so the total text, including a final notice block,
        stays within *max_size*.  The notice is a text block of its own so a
        model can see that content was dropped; when
        ``persist_large_results`` is on it carries the ``read_result`` handle
        for the full block list.

        Args:
            blocks: Content block list.
            max_size: Maximum total text size in characters.
            tool_name: Tool name for truncation metadata.

        Returns:
            The (possibly modified) content block list.
        """
        total_text = sum(
            len(b.get("text", "")) for b in blocks if b.get("type") == "text"
        )
        if total_text <= max_size:
            return blocks

        # The notice is a text block of its own, so its length comes out of
        # the budget before the remaining text is shared.  A fixed reserve
        # covers the longest form, which names the persisted result id.
        content_budget = max(max_size - CONTENT_BLOCK_MARKER_RESERVE, 0)
        text_lengths = [
            len(b.get("text", "")) for b in blocks if b.get("type") == "text"
        ]
        if content_budget:
            budgets = [content_budget * length // total_text for length in text_lengths]
            for index in range(content_budget - sum(budgets)):
                budgets[index % len(budgets)] += 1
        else:
            budgets = [0] * len(text_lengths)

        truncated: list = []
        kept_chars = 0
        next_budget = iter(budgets)
        for block in blocks:
            if block.get("type") != "text":
                truncated.append(block)
                continue
            text = block.get("text", "")
            budget = next(next_budget)
            if len(text) <= budget:
                kept_chars += len(text)
                truncated.append(block)
                continue
            kept = text[:budget]
            kept_chars += len(kept)
            truncated.append({"type": "text", "text": kept})

        result_id = None
        full_path = None
        if self._persist_large_results and self._result_store is not None:
            info = self._result_store.put_result(
                json.dumps(blocks, ensure_ascii=False, default=str),
                scope=self._current_result_scope(),
                tool_name=tool_name,
                content_type="application/json",
            )
            result_id = info.result_id
            full_path = info.path
        truncated.append(
            {
                "type": "text",
                "text": truncation_notice(
                    total_text,
                    kept_chars,
                    result_id=result_id,
                    full_path=full_path,
                ),
            }
        )
        logger.info(
            "truncated multimodal result for %s: %d -> %d chars",
            tool_name,
            total_text,
            kept_chars,
        )
        return truncated

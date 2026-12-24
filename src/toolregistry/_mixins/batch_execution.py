"""Batch tool-call execution mixin for ToolRegistry."""

from __future__ import annotations

import json
import time
import traceback as tb_module
import warnings
from typing import TYPE_CHECKING, Any, Literal

from ..llm.tool_calls import (
    API_FORMATS,
    ErrorResult,
    ResultList,
    ToolCallResult,
    build_assistant_messages,
    build_tool_result_messages,
    convert_tool_calls,
)
from .execution import _ToolError, _tool_submit_fn

if TYPE_CHECKING:
    from ..executor import ExecutionBackend
    from ..tools.tool import Tool


class BatchExecutionMixin:
    """Mixin providing batch and multi-tool call execution."""

    if TYPE_CHECKING:
        _thread_backend: ExecutionBackend
        _process_backend: ExecutionBackend
        _execution_mode: Literal["process", "thread"]
        _builtin_read_result_tool: Tool | None
        _inline_backend: ExecutionBackend
        _execution_log: Any

        def get_tool(self, tool_name: str) -> Tool | None: ...

        def _builtin_read_result_submission(
            self, tool_obj: Tool
        ) -> tuple[Any, Any]: ...

        def _resolve_backend(
            self,
            tool: Tool | None,
            execution_mode: str | None = None,
            default: str = "inline",
            async_caller: bool = False,
        ) -> ExecutionBackend: ...

        def _finalize_result(self, result: Any, tool_name: str) -> str | list: ...

        def _clean_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]: ...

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
        ) -> None: ...

        def _check_tool_access(
            self,
            tool_name: str,
            kwargs: dict[str, Any],
            invocation_id: str | None = None,
        ) -> Tool: ...

        async def _acheck_tool_access(
            self,
            tool_name: str,
            kwargs: dict[str, Any],
            invocation_id: str | None = None,
        ) -> Tool: ...

    def set_default_execution_mode(self, mode: Literal["thread", "process"]) -> None:
        """Set the default execution mode for parallel tasks.

        This sets the default mode used by :meth:`execute_tool_calls` when no
        per-call ``execution_mode`` override is provided.

        Args:
            mode (Literal["thread", "process"]): The desired execution mode.

        Raises:
            ValueError: If an invalid mode is provided.
        """
        if mode not in {"thread", "process"}:
            raise ValueError("Invalid mode. Choose 'thread' or 'process'.")
        self._execution_mode = mode

    def set_execution_mode(self, mode: Literal["thread", "process"]) -> None:
        """Deprecated: use :meth:`set_default_execution_mode` instead."""
        warnings.warn(
            "set_execution_mode() is deprecated, "
            "use set_default_execution_mode() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.set_default_execution_mode(mode)

    def _classify_tool_calls(
        self,
        generic_tool_calls: list[Any],
        invocation_id: str | None = None,
    ) -> tuple[list[Any], dict[str, Any], dict[str, float], dict[str, dict]]:
        """Separate tool calls into enabled vs disabled/denied, logging rejections.

        Uses :meth:`_check_tool_access` for permission checks so the
        access control logic is shared with :meth:`invoke`.

        Args:
            generic_tool_calls: Normalized tool call list.
            invocation_id: Invocation ID to attach to log entries.

        Returns:
            Tuple of (enabled_calls, tool_responses, call_start_times, call_arguments).
        """
        enabled_calls: list[Any] = []
        tool_responses: dict[str, Any] = {}
        call_start_times: dict[str, float] = {}
        call_arguments: dict[str, dict] = {}

        for tc in generic_tool_calls:
            try:
                args = json.loads(tc.arguments)
            except (json.JSONDecodeError, TypeError):
                args = {}

            try:
                self._check_tool_access(tc.name, args, invocation_id)
            except (KeyError, RuntimeError, PermissionError) as exc:
                tool_responses[tc.id] = _ToolError(
                    message=f"Error: {exc}",
                    exception_type=type(exc).__qualname__,
                )
            else:
                enabled_calls.append(tc)
                call_start_times[tc.id] = time.perf_counter()
                call_arguments[tc.id] = args

        return enabled_calls, tool_responses, call_start_times, call_arguments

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
    ) -> None:
        """Append an entry to the execution log if logging is enabled.

        Args:
            tool_name: Name of the tool.
            status: Execution status enum value.
            duration_ms: Execution duration in milliseconds.
            arguments: Tool call arguments.
            result: Optional result string.
            error: Optional error string.
            exception_type: Optional qualified exception class name.
            traceback: Optional formatted traceback string.
            invocation_id: Optional invocation ID grouping related calls.
            warnings: Warning messages captured during execution.
        """
        if self._execution_log is None:
            return
        from ..executor.execution_log import ExecutionLogEntry

        entry = ExecutionLogEntry.create(
            tool_name=tool_name,
            status=status,
            duration_ms=duration_ms,
            arguments=arguments,
            result=result,
            error=error,
            exception_type=exception_type,
            traceback=traceback,
            invocation_id=invocation_id,
            warnings=warnings,
        )
        self._execution_log.add(entry)

    def _submit_tool_call(
        self,
        tc: Any,
        execution_mode: str | None,
        call_arguments: dict[str, dict],
        backend: Any = None,
    ) -> Any | _ToolError:
        """Submit a single tool call using its resolved backend.

        The backend is resolved per tool via :meth:`_resolve_backend`
        (caller ``execution_mode`` > ``natural_backend`` > registry
        default), so MCP/OpenAPI tools resolve per the caller context
        (thread for sync callers, inline for async) while plain Python
        tools use the batch default (process).

        Args:
            tc: The tool call to submit.
            execution_mode: Optional caller backend override.
            call_arguments: Map of call ID to parsed arguments.
            backend: Pre-resolved backend to reuse.  When ``None`` the
                backend is resolved here; callers that already resolved it
                (e.g. :meth:`_execute_concurrent` grouping) pass it in to
                avoid a redundant resolution.

        Returns:
            An ExecutionHandle on success, or a ``_ToolError`` on failure.
        """
        function_name = tc.name
        function_args = call_arguments.get(tc.id, {})
        tool_obj = self.get_tool(function_name)
        function_args.pop("toolcall_reason", None)
        callable_func = tool_obj.callable if tool_obj else None

        if callable_func is None:
            return _ToolError(
                message=f"Error: Tool '{function_name}' not found or callable is None",
            )

        per_call_timeout = (
            tool_obj.metadata.timeout if tool_obj and tool_obj.metadata else None
        )

        if tool_obj is not None and tool_obj is self._builtin_read_result_tool:
            backend, callable_func = self._builtin_read_result_submission(tool_obj)
        elif backend is None:
            backend = self._resolve_backend(
                tool_obj, execution_mode, default=self._execution_mode
            )
        if tool_obj is not None and tool_obj is not self._builtin_read_result_tool:
            # Same thunk as invoke(): validates arguments and lets the
            # backend hand the tool its ``_ctx``.
            callable_func = _tool_submit_fn(tool_obj)

        try:
            return backend.submit(
                callable_func,
                function_args,
                execution_id=tc.id,
                timeout=per_call_timeout,
            )
        except Exception as e:
            # Safety net for a plain Python tool that resolved to the
            # process backend but cannot be pickled (e.g. a closure over
            # unpicklable state).  MCP/OpenAPI tools never reach here —
            # they resolve to thread (sync) or inline (async) via
            # natural_backend + async_caller promotion.
            if backend is self._process_backend:
                try:
                    return self._thread_backend.submit(
                        callable_func,
                        function_args,
                        execution_id=tc.id,
                        timeout=per_call_timeout,
                    )
                except Exception as e2:
                    return _ToolError(
                        message=f"Error preparing tool call {function_name}: {e2!s}",
                        exception_type=type(e2).__qualname__,
                        traceback_str=tb_module.format_exc(),
                    )
            return _ToolError(
                message=f"Error preparing tool call {function_name}: {e!s}",
                exception_type=type(e).__qualname__,
                traceback_str=tb_module.format_exc(),
            )

    def _collect_handle_result(
        self, handle: Any, tool_name: str
    ) -> str | list | _ToolError:
        """Wait for a handle and return the finalized result or a ``_ToolError``.

        Args:
            handle: An ExecutionHandle to collect.
            tool_name: Name of the tool (for error messages and finalization).

        Returns:
            The finalized result string/list, or a ``_ToolError`` on failure.
        """
        try:
            result = handle.result()
            return self._finalize_result(result, tool_name)
        except TimeoutError:
            return _ToolError(
                message=f"Error: Tool '{tool_name}' timed out",
                exception_type="TimeoutError",
                is_timeout=True,
            )
        except Exception as e:
            return _ToolError(
                message=f"Error executing {tool_name}: {e!s}",
                exception_type=type(e).__qualname__,
                traceback_str=tb_module.format_exc(),
            )

    def execute_tool_calls(
        self,
        tool_calls: list[Any],
        execution_mode: Literal["process", "thread"] | None = None,
    ) -> ResultList:
        """Execute tool calls and return structured results.

        Disabled tools are rejected with an :class:`ErrorResult` instead
        of being executed.  If logging is enabled, execution details are
        recorded.

        Args:
            tool_calls: List of tool calls to be executed in any supported format.
            execution_mode: Execution mode to use; defaults to the Executor's current mode.

        Returns:
            List of results in the same order as *tool_calls*.  Each
            element is a :class:`ToolCallResult` (success) or
            :class:`ErrorResult` (failure).
        """
        from ..utils import generate_invocation_id

        batch_inv_id = generate_invocation_id("bat")

        generic_tool_calls = convert_tool_calls(tool_calls)
        enabled_calls, tool_responses, call_start_times, call_arguments = (
            self._classify_tool_calls(generic_tool_calls, batch_inv_id)
        )

        if not enabled_calls:
            return self._wrap_results(generic_tool_calls, tool_responses)

        has_unsafe = any(
            (tool_obj := self.get_tool(tc.name)) is not None
            and not tool_obj.metadata.is_concurrency_safe
            for tc in enabled_calls
        )

        if has_unsafe:
            raw_results, call_warnings = self._execute_sequential(
                enabled_calls, execution_mode, call_arguments
            )
        else:
            raw_results, call_warnings = self._execute_concurrent(
                enabled_calls, execution_mode, call_arguments
            )
        tool_responses.update(raw_results)

        self._log_tool_call_results(
            enabled_calls,
            raw_results,
            call_start_times,
            call_arguments,
            batch_inv_id,
            call_warnings=call_warnings,
        )

        return self._wrap_results(generic_tool_calls, tool_responses)

    def _execute_sequential(
        self,
        enabled_calls: list[Any],
        execution_mode: str | None,
        call_arguments: dict[str, dict],
    ) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
        """Submit + collect each call in order (used when an unsafe tool is present)."""
        from ..executor.execution_log import warning_collector

        raw_results: dict[str, Any] = {}
        call_warnings: dict[str, tuple[str, ...]] = {}
        for tc in enabled_calls:
            handle_or_error = self._submit_tool_call(tc, execution_mode, call_arguments)
            if isinstance(handle_or_error, _ToolError):
                raw_results[tc.id] = handle_or_error
            else:
                with warning_collector("toolregistry") as wc:
                    raw_results[tc.id] = self._collect_handle_result(
                        handle_or_error, tc.name
                    )
                captured = tuple(wc.messages)
                if captured:
                    call_warnings[tc.id] = captured
        return raw_results, call_warnings

    def _execute_concurrent(
        self,
        enabled_calls: list[Any],
        execution_mode: str | None,
        call_arguments: dict[str, dict],
    ) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
        """Submit all calls concurrently, then collect results.

        On the sync path, ``_resolve_backend`` promotes inline to thread,
        so every tool gets a pool handle — submit-all then collect-all.
        """
        from ..executor.execution_log import warning_collector
        from ..executor import ExecutionHandle

        raw_results: dict[str, Any] = {}
        call_warnings: dict[str, tuple[str, ...]] = {}
        handles: list[tuple[Any, ExecutionHandle]] = []

        for tc in enabled_calls:
            handle_or_error = self._submit_tool_call(tc, execution_mode, call_arguments)
            if isinstance(handle_or_error, _ToolError):
                raw_results[tc.id] = handle_or_error
            else:
                handles.append((tc, handle_or_error))

        for tc, handle in handles:
            with warning_collector("toolregistry") as wc:
                raw_results[tc.id] = self._collect_handle_result(handle, tc.name)
            captured = tuple(wc.messages)
            if captured:
                call_warnings[tc.id] = captured

        return raw_results, call_warnings

    async def _aclassify_tool_calls(
        self,
        generic_tool_calls: list[Any],
        invocation_id: str | None = None,
    ) -> tuple[list[Any], dict[str, Any], dict[str, float], dict[str, dict]]:
        """Async twin of :meth:`_classify_tool_calls`.

        Uses :meth:`_acheck_tool_access` so async permission handlers are
        awaited natively instead of bridged through a thread pool.
        """
        enabled_calls: list[Any] = []
        tool_responses: dict[str, Any] = {}
        call_start_times: dict[str, float] = {}
        call_arguments: dict[str, dict] = {}

        for tc in generic_tool_calls:
            try:
                args = json.loads(tc.arguments)
            except (json.JSONDecodeError, TypeError):
                args = {}

            try:
                await self._acheck_tool_access(tc.name, args, invocation_id)
            except (KeyError, RuntimeError, PermissionError) as exc:
                tool_responses[tc.id] = _ToolError(
                    message=f"Error: {exc}",
                    exception_type=type(exc).__qualname__,
                )
            else:
                enabled_calls.append(tc)
                call_start_times[tc.id] = time.perf_counter()
                call_arguments[tc.id] = args

        return enabled_calls, tool_responses, call_start_times, call_arguments

    async def _aexecute_one(
        self,
        tc: Any,
        execution_mode: str | None,
        call_arguments: dict[str, dict],
    ) -> tuple[Any, tuple[str, ...]]:
        """Execute one classified tool call asynchronously.

        Returns a tuple of (result, warnings).  *result* is the
        finalized result (str/content-block list) on success or a
        :class:`_ToolError` on failure.  *warnings* contains any
        WARNING-level log messages captured during execution.
        """
        from ..executor.execution_log import warning_collector

        tool_obj = self.get_tool(tc.name)
        if tool_obj is None:
            return (
                _ToolError(
                    message=f"Error: Tool '{tc.name}' not found or callable is None",
                ),
                (),
            )

        clean_kwargs = self._clean_kwargs(call_arguments.get(tc.id, {}))
        per_call_timeout = tool_obj.metadata.timeout if tool_obj.metadata else None
        if tool_obj is self._builtin_read_result_tool:
            backend, submit_fn = self._builtin_read_result_submission(tool_obj)
        else:
            backend = self._resolve_backend(
                tool_obj,
                execution_mode,
                default=self._execution_mode,
                async_caller=True,
            )
            # Inline: pass tool.arun (async) so result_async can await.
            # Pool: pass tool.run (sync) for worker execution.
            # Bind tool_obj as default arg to avoid closure-over-loop.
            if backend is self._inline_backend:
                submit_fn = _tool_submit_fn(tool_obj, use_async=True)
            else:
                submit_fn = _tool_submit_fn(tool_obj)

        with warning_collector("toolregistry") as wc:
            try:
                handle = backend.submit(
                    submit_fn,
                    clean_kwargs,
                    execution_id=tc.id,
                    timeout=per_call_timeout,
                )
                raw = await handle.result_async()
                outcome = self._finalize_result(raw, tc.name)
            except TimeoutError:
                outcome = _ToolError(
                    message=f"Error: Tool '{tc.name}' timed out",
                    exception_type="TimeoutError",
                    is_timeout=True,
                )
            except Exception as exc:
                outcome = _ToolError(
                    message=f"Error executing {tc.name}: {exc!s}",
                    exception_type=type(exc).__qualname__,
                    traceback_str=tb_module.format_exc(),
                )
        return outcome, tuple(wc.messages)

    async def aexecute_tool_calls(
        self,
        tool_calls: list[Any],
        execution_mode: Literal["process", "thread"] | None = None,
    ) -> ResultList:
        """Async counterpart to :meth:`execute_tool_calls`.

        Runs concurrency-safe calls concurrently via ``asyncio.gather``
        over the per-tool async pipeline: inline tools (MCP/OpenAPI and
        async natives) overlap on the caller's loop, while pool-backed
        tools run off-loop and are awaited via ``result_async``.  If any
        tool is not concurrency-safe, all calls run sequentially.

        Args:
            tool_calls: Tool calls in any supported format.
            execution_mode: Optional backend override.

        Returns:
            A :class:`ResultList` in the same order as *tool_calls*.
        """
        from ..utils import generate_invocation_id

        batch_inv_id = generate_invocation_id("bat")

        generic_tool_calls = convert_tool_calls(tool_calls)
        (
            enabled_calls,
            tool_responses,
            call_start_times,
            call_arguments,
        ) = await self._aclassify_tool_calls(generic_tool_calls, batch_inv_id)

        if not enabled_calls:
            return self._wrap_results(generic_tool_calls, tool_responses)

        has_unsafe = any(
            (tool_obj := self.get_tool(tc.name)) is not None
            and not tool_obj.metadata.is_concurrency_safe
            for tc in enabled_calls
        )

        if has_unsafe:
            raw_results, call_warnings = await self._aexecute_sequential(
                enabled_calls, execution_mode, call_arguments
            )
        else:
            raw_results, call_warnings = await self._aexecute_concurrent(
                enabled_calls, execution_mode, call_arguments
            )
        tool_responses.update(raw_results)

        self._log_tool_call_results(
            enabled_calls,
            raw_results,
            call_start_times,
            call_arguments,
            batch_inv_id,
            call_warnings=call_warnings,
        )

        return self._wrap_results(generic_tool_calls, tool_responses)

    async def _aexecute_sequential(
        self,
        enabled_calls: list[Any],
        execution_mode: str | None,
        call_arguments: dict[str, dict],
    ) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
        """Await each call in order (used when an unsafe tool is present)."""
        raw_results: dict[str, Any] = {}
        call_warnings: dict[str, tuple[str, ...]] = {}
        for tc in enabled_calls:
            result, warnings = await self._aexecute_one(
                tc, execution_mode, call_arguments
            )
            raw_results[tc.id] = result
            if warnings:
                call_warnings[tc.id] = warnings
        return raw_results, call_warnings

    async def _aexecute_concurrent(
        self,
        enabled_calls: list[Any],
        execution_mode: str | None,
        call_arguments: dict[str, dict],
    ) -> tuple[dict[str, Any], dict[str, tuple[str, ...]]]:
        """Run concurrency-safe calls concurrently via ``asyncio.gather``.

        Inline tools overlap on the caller's loop; pool-backed tools run
        off-loop and are awaited via ``result_async``.  ``_aexecute_one``
        catches ``Exception`` internally; ``gather(return_exceptions=True)``
        is a second layer that also captures anything that leaks (e.g.
        ``KeyboardInterrupt``).
        """
        import asyncio

        raw_results: dict[str, Any] = {}
        call_warnings: dict[str, tuple[str, ...]] = {}
        results = await asyncio.gather(
            *(
                self._aexecute_one(tc, execution_mode, call_arguments)
                for tc in enabled_calls
            ),
            return_exceptions=True,
        )
        for tc, result in zip(enabled_calls, results):
            if isinstance(result, BaseException):
                raw_results[tc.id] = _ToolError(
                    message=f"Error executing {tc.name}: {result!s}",
                    exception_type=type(result).__qualname__,
                )
            else:
                outcome, warnings = result
                raw_results[tc.id] = outcome
                if warnings:
                    call_warnings[tc.id] = warnings
        return raw_results, call_warnings

    @staticmethod
    def _wrap_results(
        tool_calls: list[Any],
        tool_responses: dict[str, Any],
    ) -> ResultList:
        """Convert the internal responses dict into structured result objects."""
        items: list[ToolCallResult | ErrorResult] = []
        for tc in tool_calls:
            val = tool_responses.get(tc.id)
            if isinstance(val, _ToolError):
                items.append(val.to_error_result(tc))
            elif val is not None:
                items.append(ToolCallResult(id=tc.id, name=tc.name, result=val))
            else:
                items.append(
                    ErrorResult(id=tc.id, name=tc.name, message="No result produced")
                )
        return ResultList(items)

    def _log_tool_call_results(
        self,
        enabled_calls: list[Any],
        raw_results: dict[str, Any],
        call_start_times: dict[str, float],
        call_arguments: dict[str, dict],
        invocation_id: str | None = None,
        call_warnings: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        """Log execution results using :meth:`_log_tool_result`.

        Args:
            enabled_calls: List of tool calls that were executed.
            raw_results: Map of call ID to raw result (_ToolError or success value).
            call_start_times: Map of call ID to start timestamp.
            call_arguments: Map of call ID to parsed arguments.
            invocation_id: Invocation ID to attach to log entries.
            call_warnings: Map of call ID to warning tuples captured
                during execution.
        """
        if call_warnings is None:
            call_warnings = {}
        end_time = time.perf_counter()
        for tc in enabled_calls:
            start_time = call_start_times.get(tc.id, end_time)
            duration_ms = (end_time - start_time) * 1000
            raw = raw_results.get(tc.id)
            kwargs = call_arguments.get(tc.id, {})
            tc_warnings = call_warnings.get(tc.id, ())

            if isinstance(raw, _ToolError):
                self._log_tool_result(
                    tc.name,
                    kwargs,
                    error=raw,
                    duration_ms=duration_ms,
                    invocation_id=invocation_id,
                    warnings=tc_warnings,
                )
            else:
                self._log_tool_result(
                    tc.name,
                    kwargs,
                    result=raw,
                    duration_ms=duration_ms,
                    invocation_id=invocation_id,
                    warnings=tc_warnings,
                )

    def build_tool_call_messages(
        self,
        tool_calls: list[Any],
        results: list[Any],
        api_format: API_FORMATS = "openai-chat",
    ) -> list[dict[str, Any]]:
        """Build conversation messages for a tool-calling round-trip.

        Combines the assistant message (tool call requests) and the tool
        result messages into the format required by the next LLM turn.

        Args:
            tool_calls: Tool call objects in any supported format
                (as received from the LLM).
            results: Structured results from :meth:`execute_tool_calls`.
            api_format: Target API format. Defaults to ``"openai-chat"``.

        Returns:
            Conversation messages ready to extend the message history.
            When multimodal content is present, an additional user
            message is appended containing the expanded content.
        """
        from ..llm.tool_calls import _normalize_api_format
        from ..llm.content_blocks import (
            build_multimodal_user_message,
            extract_multimodal_content,
        )

        api_format = _normalize_api_format(api_format)

        generic_tool_calls = convert_tool_calls(tool_calls)

        # Align IDs: results carry the IDs from execute_tool_calls,
        # but convert_tool_calls may regenerate them (e.g. Gemini).
        result_ids = [r.id for r in results]
        for i, tc in enumerate(generic_tool_calls):
            if i < len(result_ids):
                tc.id = result_ids[i]

        # Build response dict from structured results
        response_dict: dict[str, str | list] = {}
        for r in results:
            if isinstance(r, ErrorResult):
                response_dict[r.id] = str(r)
            else:
                response_dict[r.id] = r.result

        if api_format == "rosetta-ir":
            ir_calls = [tc.to_ir() for tc in generic_tool_calls]
            ir_results = [r.to_ir() for r in results]
            return [
                {"role": "assistant", "parts": ir_calls},
                {"role": "tool", "parts": ir_results},
            ]

        text_responses, extra_user_content = extract_multimodal_content(response_dict)

        messages: list[dict[str, Any]] = []
        messages.extend(
            build_assistant_messages(generic_tool_calls, api_format=api_format)
        )
        messages.extend(
            build_tool_result_messages(
                text_responses, api_format=api_format, tool_calls=generic_tool_calls
            )
        )

        if extra_user_content:
            messages.append(
                build_multimodal_user_message(extra_user_content, api_format)
            )

        return messages

    def recover_tool_call_assistant_message(
        self,
        tool_calls: list[Any],
        results: list[Any],
        api_format: API_FORMATS = "openai-chat",
    ) -> list[dict[str, Any]]:
        """Deprecated: use :meth:`build_tool_call_messages` instead."""
        warnings.warn(
            "recover_tool_call_assistant_message() is deprecated, "
            "use build_tool_call_messages() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.build_tool_call_messages(tool_calls, results, api_format)

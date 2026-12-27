"""Built-in code execution tool for Programmatic Tool Calling (PTC).

Provides :class:`PtcTool` — a meta-tool that lets LLMs write
and execute Python code with registered tools directly callable in the
code namespace via subprocess IPC.

Code runs in an isolated subprocess via ``codecell.IpcSubprocessRuntime``.
Tool calls from the code are forwarded back to the main process via
bidirectional JSON-over-pipe IPC — tools retain full access to
connections, env vars, and process-local state.

All tool calls are logged in the registry's execution log with a
shared ``invocation_id`` (prefix ``tr_ptc_``) so the complete call
chain for a single PTC execution can be queried.

Example::

    from toolregistry import ToolRegistry

    registry = ToolRegistry()
    registry.register(search)
    registry.register(summarize)
    registry.ptc.enable()
    registry.enable_logging()

    # LLM generates:
    # tool_use("programmatic_tool_call", {
    #     "code": "data = search(query='weather')\\nprint(summarize(data))"
    # })

    # Query all tool calls from the last PTC execution:
    # log.get_entries(invocation_id=executor.last_invocation_id)

Requires the ``[ptc]`` optional dependency: ``pip install toolregistry[ptc]``
"""

from __future__ import annotations

try:
    from codecell import IpcSubprocessRuntime  # noqa: F401
    from codecell.python import PythonValidator  # noqa: F401
except ImportError as _exc:
    raise ImportError(
        "The PTC module requires the 'codecell' package. "
        "Install it with: pip install toolregistry[ptc]"
    ) from _exc

import keyword
import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..executor._execution_scope import (
    ExecutionScope,
    RecursivePtcError,
    activate_scope,
    current_scope,
)
from ..executor._types import CancelledError, ExecutionContext

if TYPE_CHECKING:
    from ..tool_registry import ToolRegistry

from ._protocol import DirectProjection, ToolProjection, validate_namespace
from ._ptc_controller import PTC_TOOL_NAME


def _python_alias(name: str, taken: set[str]) -> str:
    """Return a valid Python identifier for tool *name*, unique in *taken*.

    Every character outside ``[A-Za-z0-9_]`` becomes ``_`` (``fs/file_search-grep``
    -> ``fs_file_search_grep``).  A leading digit or a keyword gets a ``_``
    prefix or suffix.  A collision with a name already in *taken* appends a
    numeric suffix, so two tools never share one callable.

    Args:
        name: Registered tool name.
        taken: Identifiers already in use; the result is not added to it.

    Returns:
        A valid, unused identifier.
    """
    alias = re.sub(r"\W", "_", name)
    if not alias or alias[0].isdigit():
        alias = f"_{alias}"
    if keyword.iskeyword(alias):
        alias = f"{alias}_"
    candidate, n = alias, 2
    while candidate in taken:
        candidate = f"{alias}_{n}"
        n += 1
    return candidate


class PtcTool:
    """Built-in PTC meta-tool: execute Python code with tool access.

    Executes LLM-generated Python code in an **isolated subprocess**
    via ``codecell.IpcSubprocessRuntime``.  Registered tools are
    callable from the code via bidirectional IPC — tool execution
    always happens in the main process via ``registry.invoke()``.

    Tool calls are logged in the registry's execution log with a
    shared ``invocation_id`` (prefix ``tr_ptc_``).  Use
    :attr:`last_invocation_id` to query all calls from the last
    execution.

    Safety model:
        - **Subprocess isolation**: crashes and runaway code run in a
          separate process tree. Memory limits are not enforced yet.
        - **Advisory AST validation**: rejects common dangerous
          constructs before execution, but a program can get around it
          (see codecell's ``THREAT_MODEL.md``).
        - **IPC tool calling**: tools run in the main process through
          ``registry._invoke_raw()``, which applies the same access
          checks (enable state, permissions) and logging as
          ``registry.invoke()``.
        - **No cloudpickle**: tools never cross the process boundary.

    Args:
        registry: The tool registry to pull enabled tools from.
        timeout: Default execution timeout in seconds.
        runtime: Optional codecell runtime instance.  If ``None``,
            uses ``IpcSubprocessRuntime(PythonValidator())``.
        tool_timeout: Optional per-tool-call timeout in seconds.  A call
            that exceeds it raises ``ToolError`` with
            ``error_type == "ToolTimeout"`` inside the code; the abandoned
            tool call may still finish in the main process.
        max_tool_calls: Optional cap on the number of tool calls answered
            in one execution.  Calls beyond the cap raise ``ToolError``
            with ``error_type == "ToolCallLimit"``.

    Raises:
        ValueError: If ``tool_timeout`` is not positive or
            ``max_tool_calls`` is negative.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        timeout: float = 30,
        runtime: Any = None,
        *,
        tool_timeout: float | None = None,
        max_tool_calls: int | None = None,
    ) -> None:
        if tool_timeout is not None and tool_timeout <= 0:
            raise ValueError("tool_timeout must be > 0 or None")
        if max_tool_calls is not None and max_tool_calls < 0:
            raise ValueError("max_tool_calls must be >= 0 or None")
        self._registry = registry
        self._timeout = timeout
        self._tool_timeout = tool_timeout
        self._max_tool_calls = max_tool_calls
        self.last_invocation_id: str | None = None

        if runtime is not None:
            self._runtime = runtime
        else:
            # codecell is guaranteed available — checked at module import
            self._runtime = IpcSubprocessRuntime(PythonValidator())

    def _build_namespace(
        self,
        invocation_id: str,
        *,
        scope: ExecutionScope | None = None,
    ) -> dict[str, Callable[..., Any]]:
        """Build a callable namespace from enabled registry tools.

        Each tool call goes through ``registry._invoke_raw()`` with the
        shared *invocation_id*, ensuring permissions are checked and
        the call is logged.  When *scope* is given, each callback activates
        it so nested routing propagates ancestry, deadline and cancellation.

        The ``programmatic_tool_call`` tool itself is excluded to prevent
        recursive invocation.
        """
        projections: dict[str, ToolProjection] = {}
        registry = self._registry
        names = [n for n in registry.list_tools() if n != PTC_TOOL_NAME]
        # Names that are already identifiers keep their spelling; the rest get
        # an alias.  Reserving the valid names first stops an alias from
        # taking one that a later tool owns.
        taken = {n for n in names if n.isidentifier() and not keyword.iskeyword(n)}
        for name in names:
            tool = registry.get_tool(name)
            if tool is None:
                continue

            tool_name = tool.name
            if tool_name in taken:
                exposed = tool_name
            else:
                exposed = _python_alias(tool_name, taken)
                taken.add(exposed)

            def _make_invoke_fn(tn: str) -> Callable[..., Any]:
                def fn(**kwargs: Any) -> Any:
                    # Use the raw path: LLM-authored PTC code composes tool
                    # outputs as real Python values (e.g. ``s = add(...) + 1``)
                    # and relies on exceptions, so it must not receive the
                    # finalized Result that the public invoke() returns.
                    with activate_scope(scope):
                        return registry._invoke_raw(
                            tn, kwargs, invocation_id=invocation_id
                        )

                return fn

            if scope is not None:
                scope.register_alias(tool_name, exposed)
            projections[exposed] = DirectProjection(
                name=exposed,
                fn=_make_invoke_fn(tool_name),
                doc=tool.description,
            )

        validate_namespace(projections)
        return {name: proj for name, proj in projections.items()}

    def _create_scope(
        self,
        invocation_id: str,
        timeout: float | None,
        context: ExecutionContext | None,
        parent_scope: ExecutionScope | None,
    ) -> ExecutionScope:
        deadline = time.monotonic() + timeout if timeout is not None else None
        scope = ExecutionScope(
            execution_id=invocation_id,
            parent=parent_scope,
            deadline=deadline,
            in_ptc=True,
            ptc_invocation_id=invocation_id,
            label="ptc",
        )
        if context is not None and context.cancelled:
            scope.request_cancel("parent execution cancelled")
        if scope.cancelled:
            reason = scope.cancel_reason or "cancelled"
            raise CancelledError(f"Execution was cancelled: {reason}")
        return scope

    def _runtime_limits(self) -> dict[str, Any]:
        limits: dict[str, Any] = {}
        if self._tool_timeout is not None:
            limits["tool_timeout"] = self._tool_timeout
        if self._max_tool_calls is not None:
            limits["max_tool_calls"] = self._max_tool_calls
        return limits

    def _format_result(self, scope: ExecutionScope, result: Any) -> str:
        if result.timed_out or (scope.cancel_reason == "execution deadline exceeded"):
            scope.request_cancel("PTC execution timed out")
            message = "Error: execution timed out"
            timeout_tool = getattr(result, "timeout_tool", None)
            if not timeout_tool:
                timeout_tool = scope.timeout_call_label()
            if timeout_tool:
                message += f" while calling tool '{timeout_tool}'"
            return self._append_remaining_output(message, result)
        if scope.cancelled and scope.cancel_reason == "parent execution cancelled":
            return self._append_remaining_output("Error: execution cancelled", result)
        if result.return_code != 0:
            error = result.stderr.strip()
            message = f"Error:\n{error}" if error else "Error: execution failed"
            return self._append_remaining_output(message, result)
        return result.stdout

    def _finish_scope(self, scope: ExecutionScope) -> None:
        if scope.has_inflight():
            scope.request_cancel("PTC execution ended with in-flight tool calls")
            scope.retain_if_pending()

    def execute(
        self,
        code: str,
        timeout: float | None = None,
        *,
        _ctx: ExecutionContext | None = None,
    ) -> str:
        """Execute Python code in a subprocess with tool access via IPC.

        Tools registered in the registry are available as callable
        functions — the LLM can call them directly in the code.
        Tool execution happens in the main process via
        ``registry._invoke_raw()`` with the same access checks and
        logging as ``registry.invoke()``.

        Each execution establishes a host-side scope that propagates
        ancestry, cancellation and the remaining deadline to nested tool
        calls.  An outer cancellation context cancels in-flight leaf
        handles, and a timeout retains host-side handles until their actual
        cleanup (never replaying an abandoned call).

        Use ``print()`` to produce output; only stdout is captured
        and returned.

        Args:
            code: Python source code to execute.
            timeout: Maximum seconds before subprocess is killed.
                Defaults to the value set at construction time.
            _ctx: Optional execution context injected by the registry for
                outer cancellation/deadline propagation.

        Returns:
            Captured stdout on success, or an error message prefixed
            with ``"Error:"`` on failure.

        Raises:
            RecursivePtcError: If called inside an active PTC execution.
            ValueError: If AST validation rejects the code.
            SyntaxError: If the code cannot be parsed.
        """
        from ..utils import generate_invocation_id

        parent_scope = current_scope()
        if parent_scope is not None and parent_scope.in_ptc:
            raise RecursivePtcError(
                "Recursive PTC execution rejected: execution "
                f"{parent_scope.execution_id!r} "
                f"(ancestry {list(parent_scope.ancestry)!r}) is already running PTC"
            )
        inv_id = generate_invocation_id("ptc")
        self.last_invocation_id = inv_id
        effective_timeout = timeout if timeout is not None else self._timeout
        scope = self._create_scope(inv_id, effective_timeout, _ctx, parent_scope)
        ns = self._build_namespace(inv_id, scope=scope)
        limits = self._runtime_limits()
        watcher = scope.start_watch(_ctx)
        try:
            try:
                with scope.activate():
                    result = self._runtime.execute(
                        code,
                        namespace=ns,
                        timeout=effective_timeout,
                        **limits,
                    )
            except BaseException:
                scope.request_cancel("PTC execution failed")
                raise
            return self._format_result(scope, result)
        finally:
            watcher.stop()
            self._finish_scope(scope)

    @staticmethod
    def _append_remaining_output(message: str, result: Any) -> str:
        """Add output produced before a timeout or a failure to *message*."""
        parts = [message]
        stdout = result.stdout.rstrip("\n")
        if stdout:
            parts.append(stdout)
        stderr = result.stderr.rstrip("\n")
        if stderr and stderr not in message:
            parts.append(stderr)
        return "\n".join(parts)

    def run(
        self,
        code: str,
        timeout: float | None = None,
        *,
        _ctx: ExecutionContext | None = None,
    ) -> str:
        """Execute *code* and report a rejected program as text.

        :meth:`execute` raises ``ValueError`` when the AST validator blocks
        the code and ``SyntaxError`` when it does not parse.  A caller that
        is an LLM tool loop sees only a generic failure for either, so this
        entry point returns the reason as an ``"Error:"`` string, the same
        shape a runtime failure has.

        Args:
            code: Python source code to execute.
            timeout: Maximum seconds before the subprocess is killed.

        Returns:
            Captured stdout, or an ``"Error:"`` message.
        """
        try:
            return self.execute(code, timeout=timeout, _ctx=_ctx)
        except (ValueError, SyntaxError) as exc:
            return f"Error: code rejected before execution: {exc}"

"""PTC (Programmatic Tool Calling) controller.

Manages the lifecycle of the ``programmatic_tool_call`` tool — enable/disable,
runtime injection, invocation tracking.  Exposed as ``registry.ptc``.

Usage::

    registry.ptc.enable(timeout=30)
    registry.ptc.disable()
    registry.ptc.enabled           # bool
    registry.ptc.last_invocation_id  # str | None
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..tool_registry import ToolRegistry

PTC_TOOL_NAME = "programmatic_tool_call"

PTC_TOOL_DESCRIPTION = (
    "Run Python code that calls registered tools. "
    "Each tool is a function that takes keyword arguments only, for example "
    "``result = search(query='...')``. "
    "A tool name that is not a Python identifier has every other character "
    "replaced by an underscore: ``fs/file_search-grep`` becomes "
    "``fs_file_search_grep``. "
    "A call returns the tool's result as a Python value. "
    "On failure it raises ``ToolError``, a ``RuntimeError`` subclass with "
    "``.tool``, ``.error_type`` and ``.message``. "
    "Use try/except to handle failures and keep running. "
    "Return output with print(); only printed output is returned to you. "
    "On timeout, output printed so far is returned and the message names "
    "the tool call that was in flight. "
    "State does not persist between calls. "
    "The runtime is not a sandbox: file I/O, network access and unsafe "
    "imports are rejected by an advisory AST validator that can be "
    "bypassed. Use a registered tool for those tasks."
)


class PtcController:
    """Controller for Programmatic Tool Calling (PTC).

    Always present on :class:`ToolRegistry` as ``registry.ptc``.
    Call :meth:`enable` to register the ``programmatic_tool_call`` tool;
    call :meth:`disable` to unregister it.

    The controller delegates code execution to a ``codecell``
    runtime (default: ``IpcSubprocessRuntime``).  Tool calls inside
    the executed code go through ``registry._invoke_raw()``, which
    applies the same access checks (enable state, permissions) and
    logging as ``registry.invoke()``.

    Args:
        registry: The owning :class:`ToolRegistry` instance.
    """

    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry
        self._executor: Any = None  # PtcTool | None
        self._last_invocation_id: str | None = None

    @property
    def enabled(self) -> bool:
        """Whether PTC is currently enabled."""
        return self._executor is not None

    @property
    def last_invocation_id(self) -> str | None:
        """Invocation ID of the last PTC execution (``tr_ptc_...``).

        Preserved after :meth:`disable` so callers can still query
        the execution log for the last run's tool calls.

        Returns ``None`` if PTC has never been used.
        """
        if self._executor is not None:
            return self._executor.last_invocation_id
        return self._last_invocation_id

    def enable(
        self,
        *,
        timeout: float = 30,
        runtime: Any = None,
        tool_timeout: float | None = None,
        max_tool_calls: int | None = None,
    ) -> None:
        """Enable PTC and register the ``programmatic_tool_call`` tool.

        Calling ``enable()`` again while already enabled raises
        ``ValueError``.  Call :meth:`disable` first to reconfigure.

        Args:
            timeout: Default execution timeout in seconds, including time
                spent inside tool calls.
            runtime: Optional codecell runtime instance (must implement
                ``BaseRuntime``).  If ``None``, uses
                ``codecell.IpcSubprocessRuntime(PythonValidator())``.
            tool_timeout: Optional per-tool-call timeout in seconds.  On
                expiry the code receives a ``ToolError`` with
                ``error_type == "ToolTimeout"`` and continues.
            max_tool_calls: Optional cap on tool calls answered per
                execution.  Calls beyond the cap raise ``ToolError`` with
                ``error_type == "ToolCallLimit"``.

        Raises:
            ValueError: If PTC is already enabled, ``tool_timeout`` is not
                positive, or ``max_tool_calls`` is negative.
            ImportError: If the ``codecell`` package is not installed.
                Install with ``pip install toolregistry[ptc]``.
        """
        if self.enabled:
            raise ValueError(
                "PTC is already enabled. Call registry.ptc.disable() "
                "first to reconfigure."
            )

        from ._ptc_tool import PtcTool
        from ..tools.tool import Tool, ToolMetadata

        executor = PtcTool(
            self._registry,
            timeout=timeout,
            runtime=runtime,
            tool_timeout=tool_timeout,
            max_tool_calls=max_tool_calls,
        )

        code_tool = Tool.from_function(
            executor.run,
            name=PTC_TOOL_NAME,
            description=PTC_TOOL_DESCRIPTION,
            # Must run in the main process: its IPC tool callbacks go
            # through registry.invoke()/_invoke_raw, and it holds a live
            # registry reference that cannot cross a process boundary.
            # codecell 0.4 refuses concurrent executions beyond its process
            # admission limit instead of queueing them, so keep a batch of
            # PTC calls sequential rather than turning extra calls into errors.
            metadata=ToolMetadata(
                defer=False,
                natural_backend="inline",
                is_concurrency_safe=False,
            ),
        )
        self._registry.register(code_tool)

        self._executor = executor

    def disable(self) -> None:
        """Disable PTC and unregister the ``programmatic_tool_call`` tool.

        The :attr:`last_invocation_id` is preserved after disable
        so callers can still query the execution log.
        """
        if not self.enabled:
            return
        # Preserve last invocation ID before clearing executor
        self._last_invocation_id = self._executor.last_invocation_id
        self._registry._tools.pop(PTC_TOOL_NAME, None)
        self._executor = None

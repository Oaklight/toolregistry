"""Internal resident callable transport for explicit worker groups."""

from __future__ import annotations

import asyncio
import inspect
import atexit
import multiprocessing
import pickle
from collections.abc import Callable
from typing import Any

import cloudpickle

from ._protocol import ExecutionHandle
from ._helpers import should_inject_context
from ._types import ExecutionContext
from ._process_backend import ProcessPoolBackend, _CallableSerializationError


_resident_tools: dict[str, Callable[..., Any]] = {}
_resident_loop: asyncio.AbstractEventLoop | None = None


def _close_resident_loop() -> None:
    global _resident_loop
    loop, _resident_loop = _resident_loop, None
    if loop is not None:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()
            asyncio.set_event_loop(None)


def _initialize_tools(serialized: bytes) -> None:
    global _resident_tools
    _resident_tools = pickle.loads(serialized)


def _invoke_resident(tool_id: str, kwargs: dict[str, Any], progress=None) -> Any:
    fn = _resident_tools[tool_id]
    if should_inject_context(fn):
        ctx = ExecutionContext()
        if progress is not None:
            ctx._add_progress_listener(progress)
        kwargs = {**kwargs, "_ctx": ctx}
    result = fn(**kwargs)
    if inspect.iscoroutine(result):
        global _resident_loop
        if _resident_loop is None:
            _resident_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(_resident_loop)
            atexit.register(_close_resident_loop)
        return _resident_loop.run_until_complete(result)
    return result


class _ResidentWorkerBackend(ProcessPoolBackend):
    """Fixed registration snapshot; one worker provides state affinity.

    A group owns its pool generation. Registration is immutable for that
    generation; callers replace the group to change its tool definitions.
    """

    def __init__(self, tools: dict[str, Callable[..., Any]], max_workers: int = 1):
        super().__init__(max_workers=max_workers)
        self._tool_ids = frozenset(tools)
        try:
            self._serialized_tools = cloudpickle.dumps(tools)
        except Exception as exc:
            raise _CallableSerializationError(str(exc)) from exc

    def _start_context(self) -> multiprocessing.context.BaseContext:
        # Never migrate a live resident group merely because parent threads grow.
        return multiprocessing.get_context("spawn")

    def _pool_initializer(self) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        return _initialize_tools, (self._serialized_tools,)

    def _submit_registered(
        self,
        tool_id: str,
        kwargs: dict[str, Any],
        *,
        execution_id: str | None = None,
        timeout: float | None = None,
    ) -> ExecutionHandle:
        if tool_id not in self._tool_ids:
            raise KeyError(tool_id)
        return self._submit_payload(
            _invoke_resident,
            (tool_id, kwargs),
            execution_id=execution_id,
            timeout=timeout,
        )


class _DirectResidentWorkerBackend(_ResidentWorkerBackend):
    def __init__(
        self,
        tools: dict[str, Callable[..., Any]],
        max_workers: int = 1,
        *,
        max_detached_workers: int = 0,
    ):
        super().__init__(tools, max_workers)
        from ._direct_ipc import _DirectIPCGroup

        self._direct = _DirectIPCGroup(
            self._serialized_tools,
            max_workers,
            max_detached_workers=max_detached_workers,
        )

    def _submit_registered(
        self,
        tool_id: str,
        kwargs: dict[str, Any],
        *,
        execution_id: str | None = None,
        timeout: float | None = None,
        queue_timeout: float | None = None,
        execution_timeout: float | None = None,
        detached: bool = False,
        detach_after: float | None = None,
    ) -> ExecutionHandle:
        if tool_id not in self._tool_ids:
            raise KeyError(tool_id)
        return self._direct._submit_registered(
            tool_id,
            kwargs,
            execution_id=execution_id,
            timeout=timeout,
            queue_timeout=queue_timeout,
            execution_timeout=execution_timeout,
            detached=detached,
            detach_after=detach_after,
        )

    def shutdown(self, wait: bool = True) -> None:
        self._direct.shutdown(wait)
        super().shutdown(wait)

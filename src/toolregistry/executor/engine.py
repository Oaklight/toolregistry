"""Shareable ownership of execution resources, independent of tool registration."""

from typing import Any
from collections.abc import Callable

from ._protocol import ExecutionBackend, ExecutionHandle
from ._inline_backend import InlineBackend
from ._async_backend import _AsyncBackend
from ._process_backend import ProcessPoolBackend, _CallableSerializationError
from ._thread_backend import ThreadBackend
from ._resident_worker import _DirectResidentWorkerBackend


class ExecutionEngine:
    """Own lazy execution pools shared by one or more registries.

    The creator owns shutdown. Registries borrowing an engine never shut
    down its pools. No additional scheduling or IPC is added to calls.
    """

    def __init__(
        self,
        *,
        max_threads: int | None = None,
        max_processes: int | None = None,
    ) -> None:
        self.thread_backend = ThreadBackend(max_workers=max_threads)
        self.process_backend = ProcessPoolBackend(max_workers=max_processes)
        self.inline_backend = InlineBackend()
        self._async_backend = _AsyncBackend()
        self._resident_groups: dict[str, _DirectResidentWorkerBackend] = {}

    def _backend_for(self, name: str) -> ExecutionBackend:
        """Map a backend name to its backend instance."""
        if name == "async":
            return self._async_backend
        if name == "thread":
            return self.thread_backend
        if name == "process":
            return self.process_backend
        return self.inline_backend

    def _resolve_backend(
        self,
        natural: str | None,
        execution_mode: str | None = None,
        default: str = "inline",
        async_caller: bool = False,
        *,
        native_async: bool = False,
    ) -> ExecutionBackend:
        """Resolve execution mechanism, not worker isolation placement."""
        # Inline tools (MCP, OpenAPI) cannot run in a process pool — the
        # live connection state serializes via cloudpickle but the worker
        # process has no connection, causing a hang.  Block process even
        # if the caller explicitly requested it.
        if natural == "inline" and execution_mode == "process":
            execution_mode = "thread"

        if execution_mode in ("thread", "process"):
            return self._backend_for(execution_mode)

        if native_async and natural not in ("inline", "process"):
            return self._async_backend

        if natural in ("inline", "thread", "process"):
            resolved = self._backend_for(natural)
        else:
            resolved = self._backend_for(default)

        # Sync callers cannot interrupt a blocking inline callable, so
        # promote to thread where Future.result(timeout) works.
        if not async_caller and resolved is self.inline_backend:
            return self.thread_backend
        return resolved

    def _submit_batch(
        self,
        backend: ExecutionBackend,
        fn: Callable[..., Any],
        kwargs: dict[str, Any],
        *,
        execution_id: str | None = None,
        timeout: float | None = None,
    ) -> ExecutionHandle:
        """Preserve batch fallback only for proven pre-submission failures."""
        try:
            return backend.submit(
                fn, kwargs, execution_id=execution_id, timeout=timeout
            )
        except _CallableSerializationError:
            if backend is not self.process_backend:
                raise
            return self.thread_backend.submit(
                fn, kwargs, execution_id=execution_id, timeout=timeout
            )

    def _register_worker_group(
        self,
        group_id: str,
        tools: dict[str, Callable[..., Any]],
        *,
        max_workers: int = 1,
        max_detached_workers: int = 0,
    ) -> None:
        if group_id in self._resident_groups:
            raise ValueError(f"Worker group already exists: {group_id}")
        self._resident_groups[group_id] = _DirectResidentWorkerBackend(
            tools, max_workers, max_detached_workers=max_detached_workers
        )

    def _submit_registered(
        self,
        group_id: str,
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
        return self._resident_groups[group_id]._submit_registered(
            tool_id,
            kwargs,
            execution_id=execution_id,
            timeout=timeout,
            queue_timeout=queue_timeout,
            execution_timeout=execution_timeout,
            detached=detached,
            detach_after=detach_after,
        )

    def _remove_worker_group(self, group_id: str, *, wait: bool = True) -> None:
        self._resident_groups.pop(group_id).shutdown(wait=wait)

    def shutdown(self, wait: bool = False) -> None:
        """Release pools; subsequent submissions recreate them lazily."""
        self._async_backend.shutdown(wait=wait)
        self.thread_backend.shutdown(wait=wait)
        self.process_backend.shutdown(wait=wait)
        for group in self._resident_groups.values():
            group.shutdown(wait=wait)

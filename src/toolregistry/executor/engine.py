"""Shareable ownership of execution resources, independent of tool registration."""

from typing import Any
from collections.abc import Callable

from ._protocol import ExecutionBackend, ExecutionHandle
from ._inline_backend import InlineBackend
from ._async_backend import _AsyncBackend
from ._process_backend import ProcessPoolBackend, _CallableSerializationError
from ._thread_backend import ThreadBackend
from ._resident_worker import _DirectResidentWorkerBackend
from ._environment_worker import (
    DEFAULT_MAX_ENVIRONMENT_WORKERS,
    DEFAULT_REQUIRED_CAPABILITIES,
    EnvironmentExecutionHandle,
    EnvironmentTarget,
    EnvironmentWorkerBudget,
    EnvironmentWorkerGroup,
)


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
        max_environment_workers: int = DEFAULT_MAX_ENVIRONMENT_WORKERS,
        max_environment_workers_per_environment: int | None = None,
        environment_idle_lease: float | None = None,
    ) -> None:
        self.thread_backend = ThreadBackend(max_workers=max_threads)
        self.process_backend = ProcessPoolBackend(max_workers=max_processes)
        self.inline_backend = InlineBackend()
        self._async_backend = _AsyncBackend()
        self._resident_groups: dict[str, _DirectResidentWorkerBackend] = {}
        self._environment_groups: dict[tuple[str, str], EnvironmentWorkerGroup] = {}
        self._environment_budget = EnvironmentWorkerBudget(
            max_workers=max_environment_workers,
            max_workers_per_environment=max_environment_workers_per_environment,
        )
        self._environment_idle_lease = environment_idle_lease

    @property
    def environment_budget(self) -> EnvironmentWorkerBudget:
        """Shared global and per-environment worker capacity budget."""
        return self._environment_budget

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

    def _register_environment_group(
        self,
        target: EnvironmentTarget,
        *,
        max_workers: int = 1,
        max_detached_workers: int = 0,
        expected_prefix: str | None = None,
        expected_python_version: str | None = None,
        required_capabilities: Any = DEFAULT_REQUIRED_CAPABILITIES,
        handshake_timeout: float = 10.0,
        cancel_grace: float = 1.0,
        shutdown_grace: float = 1.0,
        bootstrap_path: str | None = None,
        idle_lease: float | None = None,
    ) -> None:
        """Register the worker group for an immutable environment snapshot."""
        if not isinstance(target, EnvironmentTarget):
            raise TypeError("target must be an EnvironmentTarget")
        key = (target.environment_id, target.generation_id)
        existing = self._environment_groups.get(key)
        if existing is not None:
            if existing.interpreter != target.interpreter:
                raise ValueError(
                    "Cannot retarget environment group "
                    f"{key!r} to interpreter {target.interpreter!r}"
                )
            return
        self._environment_groups[key] = EnvironmentWorkerGroup(
            target.environment_id,
            target.generation_id,
            target.interpreter,
            max_workers=max_workers,
            max_detached_workers=max_detached_workers,
            expected_prefix=expected_prefix,
            expected_python_version=expected_python_version,
            required_capabilities=required_capabilities,
            handshake_timeout=handshake_timeout,
            cancel_grace=cancel_grace,
            shutdown_grace=shutdown_grace,
            bootstrap_path=bootstrap_path,
            idle_lease=(
                idle_lease if idle_lease is not None else self._environment_idle_lease
            ),
            budget=self._environment_budget,
        )

    def _submit_environment(
        self,
        target: EnvironmentTarget,
        arguments: dict[str, Any],
        *,
        execution_id: str | None = None,
        timeout: float | None = None,
        queue_timeout: float | None = None,
        execution_timeout: float | None = None,
        detached: bool = False,
        detach_after: float | None = None,
        affinity: str | None = None,
    ) -> EnvironmentExecutionHandle:
        """Submit a call pinned to the snapshot's environment and generation."""
        if not isinstance(target, EnvironmentTarget):
            raise TypeError("target must be an EnvironmentTarget")
        key = (target.environment_id, target.generation_id)
        group = self._environment_groups.get(key)
        if group is None:
            raise KeyError(f"Environment group is not registered: {key!r}")
        if group.interpreter != target.interpreter:
            raise ValueError(
                "Environment target interpreter does not match the "
                "registered generation snapshot"
            )
        # A per-call timeout is also a worker-owned execution deadline unless
        # the caller supplied a separate execution_timeout (for example a PTC
        # scope remaining deadline).
        if execution_timeout is None and timeout is not None:
            execution_timeout = timeout
        return group._submit(
            module=target.module,
            qualname=target.qualname,
            arguments=arguments,
            tool_id=target.tool_id,
            source_id=target.source_id,
            execution_id=execution_id,
            timeout=timeout,
            queue_timeout=queue_timeout,
            execution_timeout=execution_timeout,
            detached=detached,
            detach_after=detach_after,
            affinity=affinity,
        )

    def _environment_submission_for(
        self, target: EnvironmentTarget
    ) -> Callable[..., EnvironmentExecutionHandle]:
        """Return a ``fn._environment_submission`` callback for *target*."""
        if not isinstance(target, EnvironmentTarget):
            raise TypeError("target must be an EnvironmentTarget")

        def submit(
            kwargs: dict[str, Any], **options: Any
        ) -> EnvironmentExecutionHandle:
            return self._submit_environment(target, kwargs, **options)

        return submit

    def _remove_environment_group(
        self,
        environment_id: str,
        generation_id: str,
        *,
        wait: bool = True,
    ) -> None:
        """Drain and remove one environment generation group."""
        key = (environment_id, generation_id)
        group = self._environment_groups.pop(key)
        group._mark_removed()
        group.shutdown(wait=wait)

    def shutdown(self, wait: bool = False) -> None:
        """Release pools; subsequent submissions recreate them lazily."""
        self._async_backend.shutdown(wait=wait)
        self.thread_backend.shutdown(wait=wait)
        self.process_backend.shutdown(wait=wait)
        for group in self._resident_groups.values():
            group.shutdown(wait=wait)
        for group in self._environment_groups.values():
            group.shutdown(wait=wait)

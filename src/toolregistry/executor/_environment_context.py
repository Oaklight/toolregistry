"""Host ExecutionContext bridging for direct environment-bound calls.

An environment worker runs in another interpreter and only receives strict
JSON arguments; an ``ExecutionContext`` must never cross that boundary.  This
module bridges a host-side context to a host-side environment handle instead:

* environment progress reports are forwarded into the host context's
  progress listeners;
* cancellation requested on the host context cancels the environment handle
  (cooperative cancel frame, bounded grace, never replayed);
* a context already cancelled before submission produces a terminal cancelled
  handle without dispatching to the worker.

All listeners/watchers are unsubscribed when the wrapped handle reaches a
terminal state.  Embedded execution paths never import or use this module.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from typing import Any

from ._protocol import ExecutionHandle
from ._types import (
    CancelledError,
    ExecutionContext,
    HandleStatus,
    ProgressReport,
)


class _CancelledEnvironmentHandle(ExecutionHandle):
    """Terminal handle for a call suppressed because the host context is cancelled."""

    def __init__(self, execution_id: str | None = None) -> None:
        self._execution_id = execution_id or uuid.uuid4().hex

    @property
    def execution_id(self) -> str:
        return self._execution_id

    def cancel(self) -> bool:
        return False

    def status(self) -> HandleStatus:
        return HandleStatus.CANCELLED

    def result(self, timeout: float | None = None) -> Any:
        raise CancelledError("Execution was cancelled")

    async def result_async(self, timeout: float | None = None) -> Any:
        raise CancelledError("Execution was cancelled")

    def on_progress(
        self, callback: Callable[[ProgressReport], None]
    ) -> Callable[[], None] | None:
        return None


class _ContextBridgedHandle(ExecutionHandle):
    """Forward a host ExecutionContext to/from a host-side environment handle."""

    def __init__(
        self,
        inner: ExecutionHandle,
        context: ExecutionContext,
    ) -> None:
        self._inner = inner
        self._context = context
        self._lock = threading.Lock()
        self._closed = False
        self._unsubscribe_progress: Callable[[], None] | None = None
        self._unsubscribe_cancel: Callable[[], None] | None = None
        self._attach()

    def _attach(self) -> None:
        on_progress = getattr(self._inner, "on_progress", None)
        if callable(on_progress):
            try:
                unsubscribe = on_progress(self._forward_progress)
            except Exception:  # pragma: no cover - defensive for foreign handles
                unsubscribe = None
            if callable(unsubscribe):
                self._unsubscribe_progress = unsubscribe
        self._unsubscribe_cancel = self._context._add_cancel_listener(
            self._on_context_cancel
        )
        future = getattr(self._inner, "_future", None)
        add_done = getattr(future, "add_done_callback", None)
        if callable(add_done):
            try:
                add_done(self._on_inner_done)
            except Exception:  # pragma: no cover - defensive
                pass

    def _forward_progress(self, report: ProgressReport) -> None:
        self._context._emit(report)

    def _on_context_cancel(self) -> None:
        cancel = getattr(self._inner, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # pragma: no cover - defensive
                pass

    def _on_inner_done(self, _future: Any) -> None:
        self.close()

    def close(self) -> None:
        """Detach progress and cancellation listeners (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            unsubscribe_progress = self._unsubscribe_progress
            self._unsubscribe_progress = None
            unsubscribe_cancel = self._unsubscribe_cancel
            self._unsubscribe_cancel = None
        if unsubscribe_progress is not None:
            try:
                unsubscribe_progress()
            except Exception:  # pragma: no cover - defensive
                pass
        if unsubscribe_cancel is not None:
            try:
                unsubscribe_cancel()
            except Exception:  # pragma: no cover - defensive
                pass

    @property
    def execution_id(self) -> str:
        return self._inner.execution_id

    def cancel(self) -> bool:
        cancel = getattr(self._inner, "cancel", None)
        if callable(cancel):
            return bool(cancel())
        return False

    def status(self) -> HandleStatus:
        status = getattr(self._inner, "status", None)
        if callable(status):
            return status()
        return HandleStatus.RUNNING

    def result(self, timeout: float | None = None) -> Any:
        try:
            return self._inner.result(timeout)
        finally:
            self.close()

    async def result_async(self, timeout: float | None = None) -> Any:
        try:
            return await self._inner.result_async(timeout)
        finally:
            self.close()

    def on_progress(
        self, callback: Callable[[ProgressReport], None]
    ) -> Callable[[], None] | None:
        on_progress = getattr(self._inner, "on_progress", None)
        if callable(on_progress):
            return on_progress(callback)
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def attach_environment_context(
    handle: ExecutionHandle,
    context: ExecutionContext,
) -> ExecutionHandle:
    """Wrap *handle* so *context* observes progress and drives cancellation."""
    return _ContextBridgedHandle(handle, context)


def cancelled_environment_handle(execution_id: str | None = None) -> ExecutionHandle:
    """Return a terminal cancelled handle without dispatching any call."""
    return _CancelledEnvironmentHandle(execution_id)

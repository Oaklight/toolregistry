"""Execution value types — zero toolregistry imports."""

from __future__ import annotations

import enum
import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Serializes first-use creation of lazily allocated progress and cancellation
# primitives on an ExecutionContext.  The lock is only taken when the state is
# first needed; the normal path is a plain attribute read.
_INIT_LOCK = threading.Lock()


class HandleStatus(str, enum.Enum):
    """Lifecycle status of a single execution handle."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class ProgressReport:
    """Progress update emitted by a running tool function.

    Attributes:
        fraction: 0.0-1.0, or None if indeterminate.
        message: Human-readable description of current step.
        detail: Arbitrary payload for structured progress data.
    """

    fraction: float | None = None
    message: str = ""
    detail: Any = None
    kind: str = "progress"


class _ProgressState:
    """Progress history and observers, allocated on first use."""

    __slots__ = ("callbacks", "lock", "recent")

    def __init__(self) -> None:
        self.callbacks: list[Callable[[ProgressReport], None]] | None = None
        self.lock = threading.RLock()
        self.recent: deque[ProgressReport] | None = None


class ExecutionContext:
    """Cooperative cancellation and progress reporting handle.

    Tool functions that wish to participate in cancellation/progress
    should declare a parameter named ``_ctx: ExecutionContext`` in
    their signature. The backend will auto-inject it.
    """

    __slots__ = (
        "_cancel_event_obj",
        "_cancel_listeners",
        "_cancel_requested",
        "_progress",
        "__weakref__",
    )

    def __init__(self) -> None:
        self._cancel_requested = False
        self._cancel_event_obj: threading.Event | None = None
        self._cancel_listeners: list[Callable[[], None]] | None = None
        self._progress: _ProgressState | None = None

    @property
    def cancelled(self) -> bool:
        """Check if cancellation has been requested."""
        if self._cancel_requested:
            return True
        event = self._cancel_event_obj
        return event is not None and event.is_set()

    @property
    def _cancel_event(self) -> threading.Event:
        """Return the cancellation event, creating it on first access."""
        event = self._cancel_event_obj
        if event is None:
            with _INIT_LOCK:
                event = self._cancel_event_obj
                if event is None:
                    event = threading.Event()
                    self._cancel_event_obj = event
                    if self._cancel_requested:
                        event.set()
        return event

    def check_cancelled(self) -> None:
        """Raise ``CancelledError`` if cancellation was requested.

        Cooperative tool functions should call this periodically.
        """
        event = self._cancel_event_obj
        if self._cancel_requested or (event is not None and event.is_set()):
            raise CancelledError("Execution was cancelled")

    def report_progress(
        self,
        fraction: float | None = None,
        message: str = "",
        detail: Any = None,
    ) -> None:
        """Emit a progress report to all registered listeners."""
        self._emit(ProgressReport(fraction, message, detail))

    def report_result(self, detail: Any) -> None:
        """Emit a partial result without completing the execution."""
        self._emit(ProgressReport(None, "", detail, "result"))

    def _ensure_progress(self) -> _ProgressState:
        state = self._progress
        if state is None:
            with _INIT_LOCK:
                state = self._progress
                if state is None:
                    state = _ProgressState()
                    self._progress = state
        return state

    def _emit(self, report: ProgressReport) -> None:
        state = self._progress
        if state is None:
            state = self._ensure_progress()
        lock = state.lock
        lock.acquire()
        try:
            recent = state.recent
            if recent is None:
                recent = deque(maxlen=64)
                state.recent = recent
            recent.append(report)
            callbacks = state.callbacks
            if not callbacks:
                return
            if len(callbacks) == 1:
                cb = callbacks[0]
                try:
                    cb(report)
                except Exception:
                    _LOGGER.exception("Execution progress listener failed")
                return
            for cb in tuple(callbacks):
                try:
                    cb(report)
                except Exception:
                    _LOGGER.exception("Execution progress listener failed")
        finally:
            lock.release()

    def cancel(self) -> None:
        """Request cooperative cancellation.

        Safe to call from any thread and idempotent.  Cancellation is the
        same signal backends deliver: cooperative tools observe
        :attr:`cancelled`, :meth:`check_cancelled` or the cancellation event.
        Environment-bound handles receive an environment ``cancel`` request.
        """
        self._request_cancel()

    # -- Internal API used by backends --

    def _notify_cancel_listeners(self, listeners: list[Callable[[], None]]) -> None:
        for cb in listeners:
            try:
                cb()
            except Exception:
                _LOGGER.exception("Execution cancel listener failed")

    def _add_cancel_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Register a callback fired once when cancellation is requested.

        If cancellation has already been requested the callback runs
        immediately.  Returns an idempotent unsubscribe function.
        """
        with _INIT_LOCK:
            if self.cancelled:
                fire_now = True
            else:
                fire_now = False
                if self._cancel_listeners is None:
                    self._cancel_listeners = []
                self._cancel_listeners.append(cb)
        if fire_now:
            self._notify_cancel_listeners([cb])
            return lambda: None

        def unsubscribe() -> None:
            with _INIT_LOCK:
                listeners = self._cancel_listeners
                if listeners is not None and cb in listeners:
                    listeners.remove(cb)

        return unsubscribe

    def _request_cancel(self) -> None:
        """Signal cancellation (called by backend/handle)."""
        self._cancel_requested = True
        event = self._cancel_event_obj
        if event is not None:
            event.set()
        with _INIT_LOCK:
            listeners = self._cancel_listeners
            self._cancel_listeners = None
        if listeners:
            self._notify_cancel_listeners(listeners)

    def _add_progress_listener(
        self, cb: Callable[[ProgressReport], None]
    ) -> Callable[[], None]:
        """Register a progress callback (called by handle)."""
        state = self._progress
        if state is None:
            state = self._ensure_progress()
        with state.lock:
            callbacks = state.callbacks
            if callbacks is None:
                callbacks = []
                state.callbacks = callbacks
            callbacks.append(cb)
            recent = state.recent
            if recent:
                for report in tuple(recent):
                    try:
                        cb(report)
                    except Exception:
                        _LOGGER.exception("Execution progress listener failed")

        def unsubscribe() -> None:
            with state.lock:
                current = state.callbacks
                if current is not None and cb in current:
                    current.remove(cb)

        return unsubscribe


class CancelledError(Exception):
    """Raised when a cooperatively-cancellable execution is cancelled."""

"""Execution value types — zero toolregistry imports."""

from __future__ import annotations

import enum
import threading
import logging
from collections import deque
from dataclasses import dataclass
from typing import Any
from collections.abc import Callable


class HandleStatus(str, enum.Enum):
    """Lifecycle status of a single execution handle."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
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


class ExecutionContext:
    """Cooperative cancellation and progress reporting handle.

    Tool functions that wish to participate in cancellation/progress
    should declare a parameter named ``_ctx: ExecutionContext`` in
    their signature. The backend will auto-inject it.
    """

    def __init__(self) -> None:
        self._cancel_event = threading.Event()
        self._progress_callbacks: list[Callable[[ProgressReport], None]] = []
        self._progress_lock = threading.RLock()
        self._recent_progress: deque[ProgressReport] = deque(maxlen=64)

    @property
    def cancelled(self) -> bool:
        """Check if cancellation has been requested."""
        return self._cancel_event.is_set()

    def check_cancelled(self) -> None:
        """Raise ``CancelledError`` if cancellation was requested.

        Cooperative tool functions should call this periodically.
        """
        if self._cancel_event.is_set():
            raise CancelledError("Execution was cancelled")

    def report_progress(
        self,
        fraction: float | None = None,
        message: str = "",
        detail: Any = None,
    ) -> None:
        """Emit a progress report to all registered listeners."""
        report = ProgressReport(fraction=fraction, message=message, detail=detail)
        self._emit(report)

    def report_result(self, detail: Any) -> None:
        """Emit a partial result without completing the execution."""
        self._emit(ProgressReport(detail=detail, kind="result"))

    def _emit(self, report: ProgressReport) -> None:
        with self._progress_lock:
            self._recent_progress.append(report)
            for cb in tuple(self._progress_callbacks):
                self._notify(cb, report)

    @staticmethod
    def _notify(cb: Callable[[ProgressReport], None], report: ProgressReport) -> None:
        try:
            cb(report)
        except Exception:
            logging.getLogger(__name__).exception("Execution progress listener failed")

    # -- Internal API used by backends --

    def _request_cancel(self) -> None:
        """Signal cancellation (called by backend/handle)."""
        self._cancel_event.set()

    def _add_progress_listener(
        self, cb: Callable[[ProgressReport], None]
    ) -> Callable[[], None]:
        """Register a progress callback (called by handle)."""
        with self._progress_lock:
            self._progress_callbacks.append(cb)
            for report in tuple(self._recent_progress):
                self._notify(cb, report)

        def unsubscribe() -> None:
            with self._progress_lock:
                if cb in self._progress_callbacks:
                    self._progress_callbacks.remove(cb)

        return unsubscribe


class CancelledError(Exception):
    """Raised when a cooperatively-cancellable execution is cancelled."""

"""Host-side nested execution scopes.

PTC orchestration establishes one :class:`ExecutionScope` per code execution.
Every nested tool call derives a child scope so routing can propagate the
execution ancestry, remaining deadline, cancellation and host-side handles
without ever exposing scope objects or handles to remote workers.

PTC orchestration itself holds no leaf slot.  A scope exists only to describe
the host-side call chain; backends still acquire and release their own slots
per leaf call.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

from ._protocol import ExecutionHandle
from ._types import CancelledError, ExecutionContext

#: Slot resource name used by environment worker leaves.
ENVIRONMENT_LEAF_SLOT = "environment_worker"

_WATCH_INTERVAL = 0.01


class NestedWaitDeadlockError(RuntimeError):
    """A synchronous nested wait would require a slot already held.

    Raised before enqueue so a saturation point (for example global worker
    capacity one) rejects instead of deadlocking.
    """


class RecursivePtcError(RuntimeError):
    """Raised when PTC is invoked from within an active PTC execution."""


class _ScopeState:
    """Shared cancellation, in-flight handle and context state for a tree."""

    __slots__ = (
        "lock",
        "cancel_event",
        "cancel_reason",
        "handles",
        "contexts",
        "active_calls",
        "active_labels",
        "timeout_call",
        "aliases",
        "_next_handle",
        "_next_seq",
    )

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.cancel_reason: str | None = None
        self.handles: dict[int, ExecutionHandle] = {}
        self.contexts: set[ExecutionContext] = set()
        self.active_calls = 0
        self.active_labels: list[str] = []
        self.timeout_call: str | None = None
        self.aliases: dict[str, str] = {}
        self._next_handle = 0
        self._next_seq = 0

    def has_pending_locked(self) -> bool:
        return bool(self.handles) or self.active_calls > 0


_RETAINED_LOCK = threading.Lock()
_RETAINED_STATES: set[_ScopeState] = set()


def retained_state_count() -> int:
    """Return how many finished scopes are retained for cleanup (diagnostics)."""
    with _RETAINED_LOCK:
        return len(_RETAINED_STATES)


def _release_retained_if_idle(state: _ScopeState) -> None:
    with state.lock:
        pending = state.has_pending_locked()
    if not pending:
        with _RETAINED_LOCK:
            _RETAINED_STATES.discard(state)


def _min_deadline(inherited: float | None, own: float | None) -> float | None:
    if inherited is None:
        return own
    if own is None:
        return inherited
    return min(inherited, own)


def _safe_cancel(handle: ExecutionHandle) -> None:
    try:
        handle.cancel()
    except Exception:
        # Cancellation is best effort; the handle retains its own error path.
        pass


class _CancelWatcher:
    """Watch a parent context and the scope deadline, cancelling in-flight work."""

    __slots__ = ("_scope", "_outer", "_stop", "_thread")

    def __init__(self, scope: ExecutionScope, outer: ExecutionContext | None) -> None:
        self._scope = scope
        self._outer = outer
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="tr-scope-watch"
        )

    def start(self) -> _CancelWatcher:
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            scope = self._scope
            if scope.cancelled:
                return
            if self._outer is not None and self._outer.cancelled:
                scope.request_cancel("parent execution cancelled")
                return
            deadline = scope.deadline
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    scope.request_cancel("execution deadline exceeded")
                    return
                wait = min(remaining, _WATCH_INTERVAL)
            else:
                wait = _WATCH_INTERVAL
            self._stop.wait(max(0.0, wait))

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=0.1)


class ExecutionScope:
    """One link in a host-side nested call chain.

    Child scopes share cancellation and in-flight handle accounting with their
    root, while ancestry, deadline and held leaf slots are snapshotted per
    link.  ``ancestry`` is the root-to-current tuple of execution IDs.
    """

    __slots__ = (
        "_state",
        "parent",
        "execution_id",
        "parent_id",
        "ancestry",
        "deadline",
        "in_ptc",
        "ptc_invocation_id",
        "label",
        "_inherited_held",
        "_local_held",
    )

    def __init__(
        self,
        *,
        execution_id: str,
        parent: ExecutionScope | None = None,
        deadline: float | None = None,
        in_ptc: bool = False,
        ptc_invocation_id: str | None = None,
        label: str | None = None,
    ) -> None:
        if type(execution_id) is not str or not execution_id:
            raise ValueError("execution_id must be a non-empty string")
        self._state = parent._state if parent is not None else _ScopeState()
        self.parent = parent
        self.execution_id = execution_id
        self.parent_id = parent.execution_id if parent is not None else None
        if parent is not None:
            self.ancestry = parent.ancestry + (execution_id,)
        else:
            self.ancestry = (execution_id,)
        inherited_deadline = parent.deadline if parent is not None else None
        self.deadline = _min_deadline(inherited_deadline, deadline)
        self.in_ptc = in_ptc or (parent.in_ptc if parent is not None else False)
        if ptc_invocation_id is None and parent is not None:
            ptc_invocation_id = parent.ptc_invocation_id
        self.ptc_invocation_id = ptc_invocation_id
        self.label = label
        self._inherited_held = parent.held_slots if parent is not None else frozenset()
        self._local_held: set[str] = set()

    @property
    def held_slots(self) -> frozenset[str]:
        """Leaf slot resources already held by this call chain."""
        if not self._local_held:
            return self._inherited_held
        return self._inherited_held | self._local_held

    @property
    def cancelled(self) -> bool:
        """Whether cancellation was requested for this call tree."""
        return self._state.cancel_event.is_set()

    @property
    def cancel_reason(self) -> str | None:
        """Reason for the first cancellation request, if any."""
        return self._state.cancel_reason

    def remaining_timeout(self) -> float | None:
        """Return seconds left before the scope deadline.

        Raises:
            TimeoutError: When the deadline has already expired.
        """
        deadline = self.deadline
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            name = self.label or self.execution_id
            raise TimeoutError(f"Execution deadline exceeded for {name!r}")
        return remaining

    def raise_if_unavailable(self) -> None:
        """Reject work before enqueue when cancelled or past the deadline."""
        if self.cancelled:
            reason = self.cancel_reason or "cancelled"
            raise CancelledError(f"Execution was cancelled: {reason}")
        self.remaining_timeout()

    def check_sync_wait(
        self, required_slots: tuple[str, ...] | list[str] | set[str]
    ) -> None:
        """Reject a synchronous nested wait holding a required leaf slot."""
        blocked = self.held_slots.intersection(required_slots)
        if blocked:
            names = ", ".join(sorted(blocked))
            raise NestedWaitDeadlockError(
                "Refusing synchronous nested wait before enqueue: execution "
                f"{self.execution_id!r} (ancestry {list(self.ancestry)!r}) "
                f"already holds required slot(s): {names}"
            )

    @contextlib.contextmanager
    def hold_slot(self, resource: str) -> Iterator[None]:
        """Mark *resource* as held for the duration of the block.

        Used by hosts that need to guard a nested synchronous wait.  PTC
        orchestration never holds a leaf slot.
        """
        self._local_held.add(resource)
        try:
            yield
        finally:
            self._local_held.discard(resource)

    def child(
        self,
        execution_id: str,
        *,
        label: str | None = None,
        deadline: float | None = None,
        in_ptc: bool | None = None,
        ptc_invocation_id: str | None = None,
    ) -> ExecutionScope:
        """Create a child link sharing this tree's cancellation state."""
        return ExecutionScope(
            execution_id=execution_id,
            parent=self,
            deadline=deadline,
            in_ptc=self.in_ptc if in_ptc is None else in_ptc,
            ptc_invocation_id=(
                self.ptc_invocation_id
                if ptc_invocation_id is None
                else ptc_invocation_id
            ),
            label=label,
        )

    def child_for_call(
        self, label: str, *, deadline: float | None = None
    ) -> ExecutionScope:
        """Create a uniquely identified child for one nested tool call."""
        with self._state.lock:
            self._state._next_seq += 1
            sequence = self._state._next_seq
        return self.child(
            f"{self.execution_id}.{sequence}", label=label, deadline=deadline
        )

    @contextlib.contextmanager
    def activate(self) -> Iterator[ExecutionScope]:
        """Make this scope the current contextvar value for the block."""
        token = _CURRENT_SCOPE.set(self)
        try:
            yield self
        finally:
            _CURRENT_SCOPE.reset(token)

    # -- call / handle accounting ------------------------------------------

    def begin_call(self, label: str | None = None) -> None:
        """Mark a nested call as active until :meth:`end_call`."""
        label = label or self.label or self.execution_id
        with self._state.lock:
            self._state.active_calls += 1
            self._state.active_labels.append(label)

    def end_call(self, label: str | None = None) -> None:
        """Mark a nested call finished and release retained state if idle."""
        label = label or self.label or self.execution_id
        with self._state.lock:
            if self._state.active_calls > 0:
                self._state.active_calls -= 1
            if label in self._state.active_labels:
                self._state.active_labels.remove(label)
        _release_retained_if_idle(self._state)

    def register_alias(self, tool_name: str, exposed_name: str) -> None:
        """Record the namespace name codecell uses for a registry tool."""
        with self._state.lock:
            self._state.aliases[tool_name] = exposed_name

    def note_timeout_call(self, label: str) -> None:
        """Record the tool that was in flight when the deadline expired."""
        with self._state.lock:
            if self._state.timeout_call is None:
                self._state.timeout_call = label

    def timeout_call_label(self) -> str | None:
        """Return the recorded in-flight tool's exposed namespace name."""
        with self._state.lock:
            label = self._state.timeout_call
            if label is None and self._state.active_labels:
                label = self._state.active_labels[-1]
            if label is None:
                return None
            return self._state.aliases.get(label, label)

    def register_handle(self, handle: ExecutionHandle) -> int:
        """Register one host-side handle for cancellation and retention."""
        with self._state.lock:
            self._state._next_handle += 1
            token = self._state._next_handle
            self._state.handles[token] = handle
            cancelled = self._state.cancel_event.is_set()
        if cancelled:
            _safe_cancel(handle)
        return token

    def unregister_handle(self, token: int) -> None:
        """Remove a finished host-side handle and release idle retention."""
        with self._state.lock:
            self._state.handles.pop(token, None)
        _release_retained_if_idle(self._state)

    def register_context(self, context: ExecutionContext) -> None:
        """Track a nested tool context so cancellation reaches it."""
        with self._state.lock:
            self._state.contexts.add(context)
        if self.cancelled:
            context._request_cancel()

    def unregister_context(self, context: ExecutionContext) -> None:
        """Stop tracking a nested tool context."""
        with self._state.lock:
            self._state.contexts.discard(context)

    def has_inflight(self) -> bool:
        """Whether this call tree still tracks handles or active calls."""
        with self._state.lock:
            return self._state.has_pending_locked()

    def request_cancel(self, reason: str = "cancelled") -> None:
        """Cancel the call tree and every registered host-side handle/context."""
        with self._state.lock:
            if self._state.cancel_reason is None:
                self._state.cancel_reason = reason
            if (
                reason in ("execution deadline exceeded", "PTC execution timed out")
                and self._state.timeout_call is None
                and self._state.active_labels
            ):
                self._state.timeout_call = self._state.active_labels[-1]
            self._state.cancel_event.set()
            handles = list(self._state.handles.values())
            contexts = list(self._state.contexts)
        for handle in handles:
            _safe_cancel(handle)
        for context in contexts:
            context._request_cancel()

    def retain_if_pending(self) -> bool:
        """Keep finished-scope handles alive until their actual cleanup."""
        with self._state.lock:
            pending = self._state.has_pending_locked()
        if not pending:
            return False
        with _RETAINED_LOCK:
            _RETAINED_STATES.add(self._state)
        _release_retained_if_idle(self._state)
        return True

    def start_watch(self, outer: ExecutionContext | None = None) -> _CancelWatcher:
        """Start a watcher that cancels in-flight work on parent cancel/deadline."""
        return _CancelWatcher(self, outer).start()


_CURRENT_SCOPE: ContextVar[ExecutionScope | None] = ContextVar(
    "toolregistry_execution_scope", default=None
)


def current_scope() -> ExecutionScope | None:
    """Return the active nested execution scope, if any."""
    return _CURRENT_SCOPE.get()


@contextlib.contextmanager
def activate_scope(scope: ExecutionScope | None) -> Iterator[Any]:
    """Activate *scope* when provided; no-op for ``None``."""
    if scope is None:
        yield None
        return
    with scope.activate() as active:
        yield active


def scoped_submit_fn(submit_fn: Any, scope: ExecutionScope) -> Any:
    """Wrap a submit thunk so worker threads inherit *scope*.

    Used for in-process/thread/async backends; process backends cannot carry
    a live scope object and are not wrapped.  Attributes the backends inspect
    are copied so routing is unchanged.
    """

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with scope.activate():
            return submit_fn(*args, **kwargs)

    for attr in (
        "_accepts_ctx",
        "_environment_submission",
        "_resident_submission",
    ):
        if hasattr(submit_fn, attr):
            setattr(wrapped, attr, getattr(submit_fn, attr))
    return wrapped

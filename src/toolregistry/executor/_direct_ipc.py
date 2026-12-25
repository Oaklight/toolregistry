"""Direct pipe transport for resident worker groups (internal prototype)."""

from __future__ import annotations

import heapq
import multiprocessing
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.connection import Connection
from typing import Any, cast

from ._types import ExecutionContext, ProgressReport
from ._process_backend import ProcessExecutionHandle, UnpicklableResultError
from ._resident_worker import _close_resident_loop, _initialize_tools, _invoke_resident


_MAX_PENDING = 256


class _WorkerLost(BrokenProcessPool):
    """The execution outcome is unknown; never replay automatically."""


class _QueueFull(RuntimeError):
    """Resident worker admission limit reached."""


class _ProgressFuture(Future):
    """Future that allocates an execution context only when progress is used."""

    def __init__(self) -> None:
        super().__init__()
        self._ctx: ExecutionContext | None = None
        self._deadline_token = 0

    @property
    def _progress_context(self) -> ExecutionContext:
        ctx = self._ctx
        if ctx is None:
            with self._condition:
                ctx = self._ctx
                if ctx is None:
                    ctx = self._ctx = ExecutionContext()
        return ctx

    def _emit(self, report: ProgressReport) -> None:
        self._progress_context._emit(report)


class _DirectHandle(ProcessExecutionHandle):
    def __init__(
        self,
        future: _ProgressFuture,
        execution_id: str | None,
        timeout: float | None,
        worker: _PipeWorker,
    ):
        super().__init__(future, execution_id or "", timeout)
        self._worker = worker

    @property
    def execution_id(self) -> str:
        exec_id = self._exec_id
        if not exec_id:
            with self._future._condition:
                exec_id = self._exec_id
                if not exec_id:
                    exec_id = uuid.uuid4().hex
                    self._exec_id = exec_id
        return exec_id

    def on_progress(self, callback):
        if self._progress is None:
            self._progress = cast(_ProgressFuture, self._future)._progress_context
        return self._progress._add_progress_listener(callback)

    def _hard_cancel(self) -> bool:
        if self.cancel():
            return True
        return self._worker._abort_running(self._future)


def _serve(connection: Connection, serialized: bytes) -> None:
    from ._ipc_transport import _IPCChannel

    channel = _IPCChannel(connection)
    try:
        _initialize_tools(serialized)
        while True:
            try:
                tool_id, kwargs = channel.recv_obj()
            except EOFError:
                return
            try:
                reply = (
                    True,
                    _invoke_resident(
                        tool_id,
                        kwargs,
                        lambda event: channel.send_obj(("progress", event)),
                    ),
                )
            except BaseException as exc:
                reply = (False, exc)
            try:
                channel.encode(reply)
            except Exception as exc:
                channel.encode((False, UnpicklableResultError(str(exc))))
            channel.write()
    finally:
        try:
            _close_resident_loop()
        finally:
            connection.close()


class _PipeWorker:
    def __init__(self, serialized: bytes) -> None:
        ctx = multiprocessing.get_context("spawn")
        self._connection, child = ctx.Pipe()
        self._process = ctx.Process(
            target=_serve, args=(child, serialized), daemon=False
        )
        try:
            self._process.start()
        except BaseException:
            self._connection.close()
            raise
        finally:
            child.close()
        self._lock = threading.Lock()
        self._closed = False
        self._finished = threading.Event()
        self._pending = 0
        self._broken = threading.Event()
        self._active: Future | None = None
        self._abort_reason: BaseException | None = None
        self._queue: deque[
            tuple[
                _ProgressFuture, str, dict[str, Any], float, float | None, float | None
            ]
        ] = deque()
        self._dispatch_cond = threading.Condition(self._lock)
        self._dispatch_thread: threading.Thread | None = None
        self._dispatch_stop = False
        self._deadline_cond = threading.Condition(self._lock)
        self._deadline_heap: list[
            tuple[float, int, _ProgressFuture, BaseException]
        ] = []
        self._deadline_seq = 0
        self._stale_deadlines = 0
        self._deadline_thread: threading.Thread | None = None
        self._deadline_stop = False

    def _exchange(
        self, tool_id: str, kwargs: dict[str, Any], progress: ExecutionContext
    ) -> Any:
        # Serialize before sending; an invalid argument cannot poison the pipe.
        if self._broken.is_set():
            raise _WorkerLost("Resident worker disconnected")
        channel = getattr(self, "_ipc_channel", None)
        if channel is None:
            from ._ipc_transport import _IPCChannel

            channel = _IPCChannel(self._connection)
            self._ipc_channel = channel
        channel.encode((tool_id, kwargs))
        try:
            channel.write()
            while True:
                ok, result = channel.recv_obj()
                if ok != "progress":
                    break
                progress._emit(result)
        except (EOFError, OSError) as exc:
            self._broken.set()
            raise _WorkerLost("Resident worker disconnected") from exc
        if not ok:
            raise result
        return result

    def _submit(
        self,
        tool_id: str,
        kwargs: dict[str, Any],
        *,
        queue_timeout: float | None = None,
        execution_timeout: float | None = None,
    ) -> _ProgressFuture:
        future = _ProgressFuture()
        submitted = time.monotonic() if queue_timeout is not None else 0.0
        with self._lock:
            if self._closed:
                raise RuntimeError("Worker is closed")
            if self._pending >= _MAX_PENDING:
                raise _QueueFull("Resident worker queue is full")
            if self._dispatch_thread is None:
                thread = threading.Thread(target=self._dispatch_loop, daemon=True)
                thread.start()
                self._dispatch_thread = thread
            if execution_timeout is not None and self._deadline_thread is None:
                thread = threading.Thread(target=self._deadline_loop, daemon=True)
                thread.start()
                self._deadline_thread = thread
            self._pending += 1
            self._queue.append(
                (future, tool_id, kwargs, submitted, queue_timeout, execution_timeout)
            )
            self._dispatch_cond.notify()
        return future

    def _dispatch_loop(self) -> None:
        while True:
            with self._lock:
                while not self._queue and not self._dispatch_stop:
                    self._dispatch_cond.wait()
                if not self._queue:
                    return
                work = self._queue.popleft()
            future, tool_id, kwargs, submitted, queue_timeout, execution_timeout = work
            self._run(
                future,
                tool_id,
                kwargs,
                submitted,
                queue_timeout,
                execution_timeout,
            )

    def _run(
        self,
        future: _ProgressFuture,
        tool_id: str,
        kwargs: dict[str, Any],
        submitted: float,
        queue_timeout: float | None,
        execution_timeout: float | None,
    ) -> None:
        expired = False
        token = 0
        with self._lock:
            if not future.set_running_or_notify_cancel():
                self._pending -= 1
                return
            if (
                queue_timeout is not None
                and time.monotonic() - submitted >= queue_timeout
            ):
                expired = True
                self._pending -= 1
            else:
                self._active = future
                self._abort_reason = None
                if execution_timeout is not None:
                    token = self._schedule_deadline_locked(future, execution_timeout)
        if expired:
            future.set_exception(TimeoutError("Resident queue deadline exceeded"))
            return
        error = None
        result = None
        try:
            progress: Any = future
            result = self._exchange(tool_id, kwargs, progress)
        except BaseException as exc:
            error = exc
        finally:
            with self._lock:
                error = self._abort_reason or error
                self._active = None
                self._pending -= 1
                if token:
                    self._cancel_deadline_locked(future, token)
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def _schedule_deadline_locked(
        self, future: _ProgressFuture, execution_timeout: float
    ) -> int:
        self._deadline_seq += 1
        token = self._deadline_seq
        future._deadline_token = token
        deadline = time.monotonic() + execution_timeout
        heapq.heappush(
            self._deadline_heap,
            (
                deadline,
                token,
                future,
                TimeoutError("Resident execution deadline exceeded"),
            ),
        )
        self._deadline_cond.notify()
        return token

    def _cancel_deadline_locked(self, future: _ProgressFuture, token: int) -> None:
        if future._deadline_token != token:
            return
        future._deadline_token = 0
        self._stale_deadlines += 1
        if self._stale_deadlines > 64 and self._stale_deadlines * 2 > len(
            self._deadline_heap
        ):
            self._deadline_heap = [
                entry
                for entry in self._deadline_heap
                if entry[2]._deadline_token == entry[1]
            ]
            heapq.heapify(self._deadline_heap)
            self._stale_deadlines = 0

    def _deadline_loop(self) -> None:
        while True:
            due = None
            wait_for = None
            with self._lock:
                if self._deadline_stop:
                    return
                heap = self._deadline_heap
                now = time.monotonic()
                while heap:
                    deadline, token, future, reason = heap[0]
                    if future._deadline_token != token:
                        heapq.heappop(heap)
                        self._stale_deadlines -= 1
                        continue
                    if deadline <= now:
                        heapq.heappop(heap)
                        future._deadline_token = 0
                        due = (future, reason)
                    else:
                        wait_for = deadline - now
                    break
                if due is None:
                    self._deadline_cond.wait(wait_for)
                    continue
            self._abort_running(due[0], due[1])

    def _abort_running(
        self, future: Future, reason: BaseException | None = None
    ) -> bool:
        with self._lock:
            if self._active is not future or future.done() or self._broken.is_set():
                return False
            self._abort_reason = reason or _WorkerLost(
                "Resident execution hard cancelled"
            )
            self._broken.set()
            self._process.kill()
            return True

    def _join_dispatcher(self) -> None:
        with self._lock:
            self._dispatch_stop = True
            self._dispatch_cond.notify_all()
            thread = self._dispatch_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def _stop_deadline_loop(self) -> None:
        with self._lock:
            self._deadline_stop = True
            self._deadline_cond.notify_all()
            thread = self._deadline_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def _cancel_queued(self) -> None:
        with self._lock:
            self._dispatch_stop = True
            queued = list(self._queue)
            self._queue.clear()
            self._pending -= len(queued)
            self._dispatch_cond.notify_all()
        for work in queued:
            work[0].cancel()

    def _shutdown(self, wait: bool) -> None:
        with self._lock:
            already_closed = self._closed
            self._closed = True
        if already_closed:
            if wait:
                self._finished.wait()
            return
        if wait:
            self._finish_shutdown()
        else:
            self._cancel_queued()
            with self._lock:
                self._process.kill()
            threading.Thread(target=self._finish_shutdown, daemon=True).start()

    def _finish_shutdown(self) -> None:
        try:
            self._join_dispatcher()
            self._stop_deadline_loop()
            self._connection.close()
            with self._lock:
                while self._process.exitcode is None:
                    self._process.join()
                self._process.close()
        finally:
            self._finished.set()


class _DirectIPCGroup:
    def __init__(
        self, serialized: bytes, max_workers: int = 1, *, max_detached_workers: int = 0
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
        if max_detached_workers < 0:
            raise ValueError("max_detached_workers must be nonnegative")
        self._max_detached_workers = max_detached_workers
        self._detached: set[_PipeWorker] = set()
        self._serialized = serialized
        self._max_workers = max_workers
        self._workers: list[_PipeWorker] = []
        self._lock = threading.Lock()
        self._next = 0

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
    ) -> ProcessExecutionHandle:
        if detach_after is not None and detach_after <= 0:
            raise ValueError("detach_after must be positive")
        if detached:
            return self._submit_detached(
                tool_id, kwargs, execution_id, timeout, queue_timeout, execution_timeout
            )
        with self._lock:
            workers = self._workers
            if len(workers) < self._max_workers:
                workers.append(_PipeWorker(self._serialized))
            next_index = self._next
            worker = workers[next_index % len(workers)]
            next_index += 1
            self._next = 0 if next_index >= len(workers) else next_index
            if worker._broken.is_set() or not worker._process.is_alive():
                worker._shutdown(wait=False)
                replacement = _PipeWorker(self._serialized)
                workers[workers.index(worker)] = replacement
                worker = replacement
            future = worker._submit(
                tool_id,
                kwargs,
                queue_timeout=queue_timeout,
                execution_timeout=execution_timeout,
            )
        if detach_after is not None:
            timer = threading.Timer(
                detach_after, self._detach_running, args=(worker, future)
            )
            timer.daemon = True
            future.add_done_callback(lambda _: timer.cancel())
            timer.start()
        return _DirectHandle(future, execution_id, timeout, worker)

    def _detach_running(self, worker: _PipeWorker, future: Future) -> None:
        # Only explicitly independent calls qualify. Never move queued calls.
        with self._lock, worker._lock:
            if (
                worker not in self._workers
                or len(self._detached) >= self._max_detached_workers
                or worker._active is not future
                or worker._pending != 1
                or worker._broken.is_set()
            ):
                return
            self._workers.remove(worker)
            self._detached.add(worker)
        self._retire_on_completion(worker, future)

    def _submit_detached(
        self,
        tool_id: str,
        kwargs: dict[str, Any],
        execution_id: str | None,
        timeout: float | None,
        queue_timeout: float | None,
        execution_timeout: float | None,
    ) -> ProcessExecutionHandle:
        # Explicit opt-in: fresh snapshot, no resident state migration.
        with self._lock:
            if len(self._detached) >= self._max_detached_workers:
                raise _QueueFull("Detached worker capacity exhausted")
            worker = _PipeWorker(self._serialized)
            self._detached.add(worker)
            try:
                future = worker._submit(
                    tool_id,
                    kwargs,
                    queue_timeout=queue_timeout,
                    execution_timeout=execution_timeout,
                )
            except BaseException:
                self._detached.remove(worker)
                worker._shutdown(wait=False)
                raise

        self._retire_on_completion(worker, future)
        return _DirectHandle(future, execution_id, timeout, worker)

    def _retire_on_completion(self, worker: _PipeWorker, future: Future) -> None:
        def retire(_future: Future) -> None:
            # Never join the dispatcher's own thread from its callback.
            def cleanup() -> None:
                worker._shutdown(wait=True)
                with self._lock:
                    self._detached.discard(worker)

            threading.Thread(target=cleanup, daemon=True).start()

        future.add_done_callback(retire)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            workers, self._workers = self._workers, []
            self._next = 0
            workers.extend(self._detached)
        for worker in workers:
            worker._shutdown(wait)

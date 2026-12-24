"""Direct pipe transport for resident worker groups (internal prototype)."""

from __future__ import annotations

import multiprocessing
import pickle
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.connection import Connection
from typing import Any

from ._process_backend import ProcessExecutionHandle, UnpicklableResultError
from ._resident_worker import _initialize_tools, _invoke_resident


class _WorkerLost(BrokenProcessPool):
    """The execution outcome is unknown; never replay automatically."""


class _QueueFull(RuntimeError):
    """Resident worker admission limit reached."""


class _DirectHandle(ProcessExecutionHandle):
    def __init__(
        self,
        future: Future,
        execution_id: str,
        timeout: float | None,
        worker: _PipeWorker,
    ):
        super().__init__(future, execution_id, timeout)
        self._worker = worker

    def _hard_cancel(self) -> bool:
        if self.cancel():
            return True
        return self._worker._abort_running(self._future)


def _serve(connection: Connection, serialized: bytes) -> None:
    try:
        _initialize_tools(serialized)
        while True:
            try:
                tool_id, kwargs = connection.recv()
            except EOFError:
                return
            try:
                reply = (True, _invoke_resident(tool_id, kwargs))
            except BaseException as exc:
                reply = (False, exc)
            try:
                payload = pickle.dumps(reply)
            except Exception as exc:
                payload = pickle.dumps((False, UnpicklableResultError(str(exc))))
            connection.send_bytes(payload)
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
        self._dispatcher = ThreadPoolExecutor(max_workers=1)
        self._lock = threading.Lock()
        self._closed = False
        self._broken = threading.Event()
        self._active: Future | None = None
        self._abort_reason: BaseException | None = None
        self._slots = threading.BoundedSemaphore(256)

    def _exchange(self, tool_id: str, kwargs: dict[str, Any]) -> Any:
        # Serialize before sending; an invalid argument cannot poison the pipe.
        if self._broken.is_set():
            raise _WorkerLost("Resident worker disconnected")
        payload = pickle.dumps((tool_id, kwargs))
        try:
            self._connection.send_bytes(payload)
            ok, result = pickle.loads(self._connection.recv_bytes())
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
    ) -> Future:
        future: Future = Future()
        submitted = time.monotonic()
        with self._lock:
            if self._closed:
                raise RuntimeError("Worker is closed")
            if not self._slots.acquire(blocking=False):
                raise _QueueFull("Resident worker queue is full")
            try:
                dispatch = self._dispatcher.submit(
                    self._run,
                    future,
                    tool_id,
                    kwargs,
                    submitted,
                    queue_timeout,
                    execution_timeout,
                )
            except BaseException:
                self._slots.release()
                raise

        def done(task: Future) -> None:
            self._slots.release()
            if task.cancelled():
                future.cancel()

        dispatch.add_done_callback(done)
        return future

    def _run(
        self,
        future: Future,
        tool_id: str,
        kwargs: dict[str, Any],
        submitted: float,
        queue_timeout: float | None,
        execution_timeout: float | None,
    ) -> None:
        with self._lock:
            if not future.set_running_or_notify_cancel():
                return
            if (
                queue_timeout is not None
                and time.monotonic() - submitted >= queue_timeout
            ):
                expired = True
            else:
                expired = False
                self._active = future
                self._abort_reason = None
        if expired:
            future.set_exception(TimeoutError("Resident queue deadline exceeded"))
            return
        timer = None
        if execution_timeout is not None:
            timer = threading.Timer(
                execution_timeout,
                self._abort_running,
                args=(future, TimeoutError("Resident execution deadline exceeded")),
            )
            timer.daemon = True
            timer.start()
        error = None
        result = None
        try:
            result = self._exchange(tool_id, kwargs)
        except BaseException as exc:
            error = exc
        finally:
            with self._lock:
                error = self._abort_reason or error
                self._active = None
            if timer is not None:
                timer.cancel()
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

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

    def _shutdown(self, wait: bool) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if wait:
            self._finish_shutdown()
        else:
            self._dispatcher.shutdown(wait=False, cancel_futures=True)
            self._process.kill()
            threading.Thread(target=self._finish_shutdown, daemon=True).start()

    def _finish_shutdown(self) -> None:
        self._dispatcher.shutdown(wait=True)
        self._connection.close()
        self._process.join()
        self._process.close()


class _DirectIPCGroup:
    def __init__(self, serialized: bytes, max_workers: int = 1) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be positive")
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
    ) -> ProcessExecutionHandle:
        with self._lock:
            if len(self._workers) < self._max_workers:
                self._workers.append(_PipeWorker(self._serialized))
            worker = self._workers[self._next % len(self._workers)]
            self._next += 1
            if worker._broken.is_set() or not worker._process.is_alive():
                worker._shutdown(wait=False)
                replacement = _PipeWorker(self._serialized)
                self._workers[self._workers.index(worker)] = replacement
                worker = replacement
            future = worker._submit(
                tool_id,
                kwargs,
                queue_timeout=queue_timeout,
                execution_timeout=execution_timeout,
            )
        return _DirectHandle(future, execution_id or uuid.uuid4().hex, timeout, worker)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            workers, self._workers = self._workers, []
            self._next = 0
        for worker in workers:
            worker._shutdown(wait)

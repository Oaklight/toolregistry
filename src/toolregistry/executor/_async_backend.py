"""Internal persistent coroutine runtime."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from ._helpers import should_inject_context
from ._thread_backend import ThreadExecutionHandle
from ._types import ExecutionContext


class _AsyncQueueFull(RuntimeError):
    """Native async runtime admission limit reached."""


class _AsyncHandle(ThreadExecutionHandle):
    def __init__(self, future, exec_id, ctx, timeout, cancel_task, runtime_thread):
        super().__init__(future, exec_id, ctx, timeout)
        self._cancel_task = cancel_task
        self._runtime_thread = runtime_thread

    def result(self, timeout: float | None = None) -> Any:
        if (
            threading.current_thread() is self._runtime_thread
            and not self._future.done()
        ):
            raise RuntimeError(
                "Cannot synchronously wait on the native async runtime thread"
            )
        return super().result(timeout)

    def cancel(self) -> bool:
        if self._future.done():
            return False
        super().cancel()
        self._cancel_task()
        return True


class _AsyncRuntime:
    def __init__(self, capacity: int) -> None:
        self._slots = threading.BoundedSemaphore(capacity)
        self.loop = asyncio.new_event_loop()
        self.tasks: set[asyncio.Task] = set()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.run_until_complete(self.loop.shutdown_default_executor())
        finally:
            self.loop.close()

    def submit(self, fn, kwargs, exec_id, ctx, timeout):
        if not self._slots.acquire(blocking=False):
            raise _AsyncQueueFull("Native async runtime admission limit reached")
        future: Future = Future()
        future.add_done_callback(lambda _: self._slots.release())
        task: asyncio.Task | None = None
        cancel_requested = False

        async def invoke():
            return await fn(**kwargs)

        def complete(done: asyncio.Task) -> None:
            self.tasks.discard(done)
            if done.cancelled():
                from ._types import CancelledError

                future.set_exception(CancelledError())
            elif (error := done.exception()) is not None:
                future.set_exception(error)
            else:
                future.set_result(done.result())

        def start() -> None:
            nonlocal task
            if not future.set_running_or_notify_cancel():
                return
            task = self.loop.create_task(invoke())
            self.tasks.add(task)
            task.add_done_callback(complete)
            if cancel_requested:
                task.cancel()

        def cancel() -> None:
            nonlocal cancel_requested
            cancel_requested = True
            if task is not None:
                task.cancel()

        def request_cancel() -> None:
            try:
                self.loop.call_soon_threadsafe(cancel)
            except RuntimeError:
                pass

        try:
            self.loop.call_soon_threadsafe(start)
        except BaseException:
            future.cancel()
            raise
        return _AsyncHandle(future, exec_id, ctx, timeout, request_cancel, self.thread)

    def shutdown(self, wait: bool) -> None:
        async def drain():
            tasks = tuple(self.tasks)
            if not wait:
                for task in tasks:
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        done = asyncio.run_coroutine_threadsafe(drain(), self.loop)
        done.add_done_callback(lambda _: self.loop.call_soon_threadsafe(self.loop.stop))
        if wait and threading.current_thread() is not self.thread:
            self.thread.join()


class _AsyncBackend:
    def __init__(self, capacity: int = 256) -> None:
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self._capacity = capacity
        self._lock = threading.Lock()
        self._runtime: _AsyncRuntime | None = None

    def submit(
        self,
        fn: Callable[..., Any],
        kwargs: dict[str, Any],
        *,
        execution_id: str | None = None,
        timeout: float | None = None,
    ):
        environment = getattr(fn, "_environment_submission", None)
        if environment is not None:
            return environment(kwargs, execution_id=execution_id, timeout=timeout)
        ctx = None
        if should_inject_context(fn):
            supplied = kwargs.get("_ctx")
            ctx = (
                supplied
                if isinstance(supplied, ExecutionContext)
                else ExecutionContext()
            )
            kwargs = {**kwargs, "_ctx": ctx}
        with self._lock:
            if self._runtime is None:
                self._runtime = _AsyncRuntime(self._capacity)
            return self._runtime.submit(
                fn, kwargs, execution_id or uuid.uuid4().hex, ctx, timeout
            )

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            runtime, self._runtime = self._runtime, None
        if runtime is not None:
            runtime.shutdown(wait)

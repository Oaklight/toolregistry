import asyncio
import time

import pytest

from toolregistry.executor.engine import ExecutionEngine
from toolregistry.executor._types import HandleStatus


def test_native_async_concurrency():
    engine = ExecutionEngine()
    backend = engine._backend_for("async")

    async def task():
        await asyncio.sleep(0.1)
        return id(asyncio.get_running_loop())

    try:
        start = time.monotonic()
        handles = [backend.submit(task, {}) for _ in range(20)]
        assert len({h.result(5) for h in handles}) == 1
        assert time.monotonic() - start < 1
        assert handles[0].status() == HandleStatus.COMPLETED
        assert backend.submit(task, {}).result(5) == handles[0].result()
    finally:
        engine.shutdown(wait=True)


@pytest.mark.asyncio
async def test_native_async_wait_and_cancel():
    engine = ExecutionEngine()
    backend = engine._backend_for("async")

    async def task():
        await asyncio.sleep(0.2)
        return 42

    try:
        h = backend.submit(task, {})
        with pytest.raises(TimeoutError):
            await h.result_async(0.01)
        assert await h.result_async(5) == 42
        h = backend.submit(task, {})
        await asyncio.sleep(0.02)
        assert h.cancel()
        with pytest.raises(Exception):
            await h.result_async(5)
        assert h.status() == HandleStatus.CANCELLED
    finally:
        engine.shutdown(wait=True)


def test_native_async_admission_and_recreation():
    from toolregistry.executor._async_backend import _AsyncBackend, _AsyncQueueFull

    backend = _AsyncBackend(capacity=1)

    async def task():
        await asyncio.sleep(0.2)
        return 42

    try:
        first = backend.submit(task, {})
        with pytest.raises(_AsyncQueueFull):
            backend.submit(task, {})
        assert first.result(5) == 42
        assert backend.submit(task, {}).result(5) == 42
        backend.shutdown()
        assert backend.submit(task, {}).result(5) == 42
    finally:
        backend.shutdown()


def test_native_async_context_exception_and_reentry():
    import contextvars
    from toolregistry.executor._async_backend import _AsyncBackend

    backend = _AsyncBackend()
    value = contextvars.ContextVar("value", default=0)

    async def inner():
        return value.get()

    async def outer():
        handle = backend.submit(inner, {})
        with pytest.raises(RuntimeError, match="synchronously wait"):
            handle.result()
        return await handle.result_async()

    async def fail():
        raise ValueError("expected")

    try:
        value.set(42)
        assert backend.submit(outer, {}).result(5) == 42
        with pytest.raises(ValueError, match="expected"):
            backend.submit(fail, {}).result(5)
    finally:
        backend.shutdown()


def test_native_async_concurrent_shutdown():
    from concurrent.futures import ThreadPoolExecutor
    from toolregistry.executor._async_backend import _AsyncBackend

    backend = _AsyncBackend()

    async def task():
        await asyncio.sleep(0.01)
        return 42

    def run(i):
        if i % 5 == 0:
            backend.shutdown(wait=True)
        return backend.submit(task, {}).result(5)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert list(pool.map(run, range(40))) == [42] * 40
    finally:
        backend.shutdown()

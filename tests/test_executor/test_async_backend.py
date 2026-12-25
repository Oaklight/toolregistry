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

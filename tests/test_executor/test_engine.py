import itertools
import threading
from unittest.mock import Mock

import pytest


from toolregistry.api import ExecutionEngine, ToolRegistry


def test_shared_engine_lifetime():
    engine = ExecutionEngine(max_threads=2, max_processes=1)
    first = ToolRegistry(engine=engine)
    second = ToolRegistry(engine=engine)
    try:
        assert first._thread_backend is second._thread_backend
        assert first._process_backend is second._process_backend
        assert first._inline_backend is second._inline_backend
        backend = engine.thread_backend
        assert backend.submit(lambda: 1, {}).result() == 1
        pool = backend._pool
        first.close()
        assert backend._pool is pool
        assert second._thread_backend.submit(lambda: 2, {}).result() == 2
        second.close()
        assert backend._pool is pool
    finally:
        engine.shutdown(wait=True)
    assert engine.thread_backend._pool is None


def test_default_engine_is_owned():
    registry = ToolRegistry()
    backend = registry._thread_backend
    assert backend.submit(lambda: 1, {}).result() == 1
    registry.close(wait=True)
    assert backend._pool is None


@pytest.mark.parametrize(
    "natural,override,default,async_caller",
    list(
        itertools.product(
            (None, "inline", "thread", "process", "unknown"),
            (None, "thread", "process"),
            ("inline", "thread", "process"),
            (False, True),
        )
    ),
)
def test_routing_matrix(natural, override, default, async_caller):
    engine = ExecutionEngine()
    expected = override or (
        natural if natural in ("inline", "thread", "process") else default
    )
    if natural == "inline" and override == "process":
        expected = "thread"
    if expected == "inline" and not async_caller:
        expected = "thread"
    assert engine._resolve_backend(natural, override, default, async_caller) is getattr(
        engine, expected + "_backend"
    )


def test_batch_fallback_only_before_submission(monkeypatch):
    engine = ExecutionEngine()
    lock = threading.Lock()

    def tool():
        with lock:
            return 42

    try:
        assert engine._submit_batch(engine.process_backend, tool, {}).result() == 42
        thread_submit = Mock()
        monkeypatch.setattr(engine.thread_backend, "submit", thread_submit)
        monkeypatch.setattr(
            engine.process_backend,
            "submit",
            Mock(side_effect=RuntimeError("unknown submission state")),
        )
        with pytest.raises(RuntimeError, match="unknown submission state"):
            engine._submit_batch(engine.process_backend, tool, {})
        thread_submit.assert_not_called()
    finally:
        engine.shutdown(wait=True)

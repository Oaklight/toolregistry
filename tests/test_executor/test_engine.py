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

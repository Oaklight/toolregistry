import os

import pytest

from toolregistry.api import ExecutionEngine


def test_resident_state_and_group_lifecycle():
    state = []

    def append(value):
        state.append(value)
        return os.getpid(), list(state)

    engine = ExecutionEngine()
    try:
        engine._register_worker_group("a", {"append": append})
        engine._register_worker_group("b", {"append": append})
        first = engine._submit_registered("a", "append", {"value": 1}).result(10)
        second = engine._submit_registered("a", "append", {"value": 2}).result(10)
        other = engine._submit_registered("b", "append", {"value": 3}).result(10)
        assert first[0] == second[0] != other[0]
        assert first[1] == [1] and second[1] == [1, 2] and other[1] == [3]
        assert state == []
        with pytest.raises(KeyError):
            engine._submit_registered("a", "missing", {})
        with pytest.raises(ValueError):
            engine._register_worker_group("a", {})
        engine._remove_worker_group("a")
        with pytest.raises(KeyError):
            engine._submit_registered("a", "append", {})
    finally:
        engine.shutdown(wait=True)


def test_resident_async_callable():
    async def echo(value):
        return value

    engine = ExecutionEngine()
    try:
        engine._register_worker_group("a", {"echo": echo})
        assert engine._submit_registered("a", "echo", {"value": 42}).result(10) == 42
    finally:
        engine.shutdown(wait=True)


def test_registry_resident_binding():
    from toolregistry.api import ToolRegistry

    registry = ToolRegistry()
    state = []

    def append(value: int) -> int:
        """Append a value and return the count."""
        state.append(value)
        return len(state)

    registry.register(append)
    try:
        registry._bind_resident_group("g", ["append"])
        assert (
            registry.invoke("append", {"value": 1}, execution_mode="process").result
            == "1"
        )
        assert (
            registry.invoke("append", {"value": 2}, execution_mode="process").result
            == "2"
        )
        assert state == []
        registry._unbind_resident_group("g")
    finally:
        registry.close(wait=True)


def test_direct_worker_loss_no_replay(tmp_path):
    from concurrent.futures.process import BrokenProcessPool
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    marker = tmp_path / "calls"

    def crash():
        with marker.open("a") as f:
            f.write("once\n")
        os._exit(7)

    backend = _DirectResidentWorkerBackend({"crash": crash, "echo": lambda: 42})
    try:
        with pytest.raises(BrokenProcessPool):
            backend._submit_registered("crash", {}).result(10)
        assert backend._submit_registered("echo", {}).result(10) == 42
        assert marker.read_text() == "once\n"
    finally:
        backend.shutdown()


def test_direct_worker_shutdown_and_cancel():
    import time
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    backend = _DirectResidentWorkerBackend({"sleep": lambda secs: time.sleep(secs)})
    try:
        running = backend._submit_registered("sleep", {"secs": 10})
        queued = backend._submit_registered("sleep", {"secs": 10})
        assert queued.cancel()
        start = time.monotonic()
        backend.shutdown(wait=False)
        assert time.monotonic() - start < 2
        with pytest.raises(Exception):
            running.result(5)
    finally:
        backend.shutdown()

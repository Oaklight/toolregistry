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


def test_supervisor_deadlines_and_recovery():
    import time
    from toolregistry.executor._direct_ipc import _WorkerLost

    engine = ExecutionEngine()
    engine._register_worker_group(
        "g", {"sleep": lambda secs: time.sleep(secs), "echo": lambda: 42}
    )
    try:
        first = engine._submit_registered("g", "echo", {})
        assert first.result(10) == 42
        running = engine._submit_registered("g", "sleep", {"secs": 0.3})
        queued = engine._submit_registered("g", "echo", {}, queue_timeout=0.01)
        with pytest.raises(TimeoutError):
            running.result(0.01)
        assert running.result(5) is None
        with pytest.raises(TimeoutError, match="queue deadline"):
            queued.result(5)
        expired = engine._submit_registered(
            "g", "sleep", {"secs": 10}, execution_timeout=0.1
        )
        with pytest.raises(TimeoutError, match="execution deadline"):
            expired.result(5)
        assert engine._submit_registered("g", "echo", {}).result(5) == 42
        running = engine._submit_registered("g", "sleep", {"secs": 10})
        until = time.monotonic() + 5
        while not running._future.running() and time.monotonic() < until:
            time.sleep(0.001)
        assert running._hard_cancel()
        with pytest.raises(_WorkerLost):
            running.result(5)
        assert engine._submit_registered("g", "echo", {}).result(5) == 42
    finally:
        engine.shutdown(wait=False)


def test_supervisor_backpressure():
    import time
    from toolregistry.executor._direct_ipc import _QueueFull

    engine = ExecutionEngine()
    engine._register_worker_group("g", {"sleep": lambda secs: time.sleep(secs)})
    try:
        handles = [
            engine._submit_registered("g", "sleep", {"secs": 10}) for _ in range(256)
        ]
        with pytest.raises(_QueueFull):
            engine._submit_registered("g", "sleep", {"secs": 10})
        assert handles[-1].cancel()
    finally:
        engine.shutdown(wait=False)


def test_elastic_detachment():
    import time
    from toolregistry.executor._direct_ipc import _QueueFull

    engine = ExecutionEngine()
    engine._register_worker_group(
        "g",
        {"sleep": lambda secs: time.sleep(secs), "pid": os.getpid},
        max_detached_workers=1,
    )
    try:
        pid = engine._submit_registered("g", "pid", {}).result(5)
        long = engine._submit_registered("g", "sleep", {"secs": 2}, detached=True)
        with pytest.raises(_QueueFull):
            engine._submit_registered("g", "pid", {}, detached=True)
        assert engine._submit_registered("g", "pid", {}).result(5) == pid
        assert long.result(5) is None
        group = engine._resident_groups["g"]._direct
        until = time.monotonic() + 5
        while group._detached and time.monotonic() < until:
            time.sleep(0.01)
        assert not group._detached
        long = engine._submit_registered("g", "sleep", {"secs": 2}, detach_after=0.05)
        until = time.monotonic() + 1
        while not group._detached and time.monotonic() < until:
            time.sleep(0.01)
        assert group._detached
        assert engine._submit_registered("g", "pid", {}).result(5) != pid
        assert long.result(5) is None
    finally:
        engine.shutdown(wait=True)


def test_resident_async_loop_affinity():
    import asyncio

    loops = []

    async def check():
        loop = asyncio.get_running_loop()
        loops.append(loop)
        return all(previous is loop for previous in loops)

    engine = ExecutionEngine()
    try:
        engine._register_worker_group("async", {"check": check})
        for _ in range(3):
            assert engine._submit_registered("async", "check", {}).result(10)
    finally:
        engine.shutdown(wait=True)


def test_supervisor_deadline_reuse_and_late_progress():
    import time

    def early(_ctx):
        _ctx.report_result("early")
        time.sleep(0.2)
        return "final"

    engine = ExecutionEngine()
    try:
        engine._register_worker_group("g", {"echo": lambda: 42, "early": early})
        for _ in range(80):
            handle = engine._submit_registered("g", "echo", {}, execution_timeout=30)
            assert handle.result(10) == 42
        handle = engine._submit_registered("g", "early", {})
        time.sleep(0.05)
        events = []
        handle.on_progress(events.append)
        assert handle.result(10) == "final"
        assert [event.detail for event in events] == ["early"]
    finally:
        engine.shutdown(wait=True)


def test_direct_large_payload_and_progress_order():
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    payload = bytes(range(256)) * (1024 * 1024 // 256)

    def echo(data):
        return data

    def emit(_ctx, data):
        _ctx.report_result({"phase": "progress", "data": data})
        return data

    backend = _DirectResidentWorkerBackend({"echo": echo, "emit": emit})
    try:
        for _ in range(2):
            handle = backend._submit_registered("echo", {"data": payload})
            assert handle.result(30) == payload
        events = []
        handle = backend._submit_registered("emit", {"data": payload})
        handle.on_progress(lambda event: events.append(event.detail))
        assert handle.result(30) == payload
        assert events == [{"phase": "progress", "data": payload}]
    finally:
        backend.shutdown()


def test_direct_unpicklable_argument_keeps_worker_usable():
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    backend = _DirectResidentWorkerBackend({"echo": lambda value: value})
    try:
        with pytest.raises(Exception):
            backend._submit_registered("echo", {"value": lambda: None}).result(10)
        assert backend._submit_registered("echo", {"value": "ok"}).result(10) == "ok"
    finally:
        backend.shutdown()


def test_direct_unpicklable_result_raises_actionable_error():
    import threading

    from toolregistry.executor._process_backend import UnpicklableResultError
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    def bad():
        return threading.Lock()

    backend = _DirectResidentWorkerBackend({"bad": bad, "echo": lambda v: v})
    try:
        with pytest.raises(UnpicklableResultError):
            backend._submit_registered("bad", {}).result(10)
        assert backend._submit_registered("echo", {"v": 7}).result(10) == 7
    finally:
        backend.shutdown()


def test_ipc_channel_fallback_framing(monkeypatch):
    import multiprocessing

    from toolregistry.executor import _ipc_transport
    from toolregistry.executor._ipc_transport import _IPCChannel

    monkeypatch.setattr(_ipc_transport, "_RAW_FD_SUPPORTED", False)
    monkeypatch.setattr(_ipc_transport, "_SMALL_FRAME_LIMIT", 64)
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        first = {"payload": b"x" * 4096}
        sender.send_obj(first)
        assert receiver.recv_obj() == first
        sender.send_obj({"small": 1})
        assert receiver.recv_obj() == {"small": 1}
    finally:
        left.close()
        right.close()


def test_ipc_channel_releases_large_buffers(monkeypatch):
    import multiprocessing

    from toolregistry.executor import _ipc_transport
    from toolregistry.executor._ipc_transport import _IPCChannel

    monkeypatch.setattr(_ipc_transport, "_MAX_RETAINED_BUFFER", 64)
    monkeypatch.setattr(_ipc_transport, "_SMALL_FRAME_LIMIT", 64)
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        large = {"payload": b"z" * 1024}
        sender.send_obj(large)
        assert receiver.recv_obj() == large
        assert len(sender._send_buffer) == _ipc_transport._HEADER.size
        assert sender._pending_payload is None
        assert len(receiver._recv_buffer) <= 64
        small = {"ok": 1}
        sender.send_obj(small)
        assert receiver.recv_obj() == small
    finally:
        left.close()
        right.close()


def test_ipc_channel_pipelined_small_frames():
    import multiprocessing

    from toolregistry.executor._ipc_transport import _IPCChannel
    from toolregistry.executor._types import ProgressReport

    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        frames = [("progress", ProgressReport(detail=i)) for i in range(64)]
        frames.append((True, {"payload": b"x" * 128}))
        for frame in frames:
            sender.send_obj(frame)
        assert [receiver.recv_obj() for _ in frames] == frames
    finally:
        left.close()
        right.close()


def test_ipc_channel_mixed_small_and_large_frames(monkeypatch):
    import multiprocessing

    from toolregistry.executor import _ipc_transport
    from toolregistry.executor._ipc_transport import _IPCChannel

    monkeypatch.setattr(_ipc_transport, "_SMALL_FRAME_LIMIT", 64)
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        frames = [
            {"ok": 1},
            {"payload": b"z" * 1024},
            (True, b"x" * 16),
            {"payload": b"y" * 2048},
            ("progress", {"index": 3}),
        ]
        for frame in frames:
            sender.send_obj(frame)
        assert [receiver.recv_obj() for _ in frames] == frames
    finally:
        left.close()
        right.close()


class _SlottedPayload:
    __slots__ = ("value", "link")

    def __init__(self, value, link=None):
        self.value = value
        self.link = link


class _DictPayload:
    def __init__(self, value, link=None):
        self.value = value
        self.link = link


def test_ipc_channel_round_trips_cycles_and_custom_objects():
    import multiprocessing

    from toolregistry.executor._ipc_transport import _IPCChannel

    cyclic_list = []
    cyclic_list.append(cyclic_list)
    cyclic_dict = {}
    cyclic_dict["self"] = cyclic_dict
    slotted = _SlottedPayload("a")
    slotted.link = slotted
    dict_obj = _DictPayload({"nested": cyclic_list})
    dict_obj.link = cyclic_dict
    payload = {
        "cycles": [cyclic_list, cyclic_dict],
        "slotted": slotted,
        "dict": dict_obj,
    }
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        sender.send_obj(payload)
        value = receiver.recv_obj()
        assert value["slotted"] is value["slotted"].link
        assert value["dict"].link["self"] is value["dict"].link
        assert value["cycles"][0][0] is value["cycles"][0]
        assert value["cycles"][1]["self"] is value["cycles"][1]
        assert value["dict"].value["nested"][0] is value["cycles"][0]
    finally:
        left.close()
        right.close()


def test_ipc_channel_raw_and_fallback_wire_compatibility(monkeypatch):
    import multiprocessing

    from toolregistry.executor import _ipc_transport
    from toolregistry.executor._ipc_transport import _IPCChannel

    if not _ipc_transport._RAW_FD_SUPPORTED:
        pytest.skip("raw fd transport is not supported on this platform")
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        frames = [
            {"small": b"x" * 32},
            {"large": b"y" * (64 * 1024)},
            ("progress", {"index": 1}),
        ]
        sender = _IPCChannel(left)
        monkeypatch.setattr(_ipc_transport, "_RAW_FD_SUPPORTED", False)
        receiver = _IPCChannel(right)
        for frame in frames:
            sender.send_obj(frame)
            assert receiver.recv_obj() == frame

        fallback_sender = _IPCChannel(right)
        monkeypatch.setattr(_ipc_transport, "_RAW_FD_SUPPORTED", True)
        raw_receiver = _IPCChannel(left)
        for frame in frames:
            fallback_sender.send_obj(frame)
            assert raw_receiver.recv_obj() == frame
    finally:
        left.close()
        right.close()


def test_ipc_channel_fallback_large_and_pipelined_frames(monkeypatch):
    import multiprocessing

    from toolregistry.executor import _ipc_transport
    from toolregistry.executor._ipc_transport import _IPCChannel

    monkeypatch.setattr(_ipc_transport, "_RAW_FD_SUPPORTED", False)
    monkeypatch.setattr(_ipc_transport, "_SMALL_FRAME_LIMIT", 64)
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        frames = [{"payload": b"a" * 1024}, ("progress", {"i": 1}), {"ok": 2}]
        for frame in frames:
            sender.send_obj(frame)
        assert [receiver.recv_obj() for _ in frames] == frames
    finally:
        left.close()
        right.close()


def test_ipc_channel_handles_partial_writes(monkeypatch):
    import multiprocessing
    import os

    from toolregistry.executor import _ipc_transport
    from toolregistry.executor._ipc_transport import _IPCChannel

    if not _ipc_transport._RAW_FD_SUPPORTED:
        pytest.skip("raw fd transport is not supported on this platform")
    original_writev = os.writev

    def limited_writev(fd, buffers):
        limited = []
        remaining = 3
        for buffer in buffers:
            view = memoryview(buffer)
            if len(view) > remaining:
                limited.append(view[:remaining])
                break
            limited.append(view)
            remaining -= len(view)
            if not remaining:
                break
        return original_writev(fd, limited)

    monkeypatch.setattr(_ipc_transport.os, "writev", limited_writev)
    left, right = multiprocessing.get_context("spawn").Pipe()
    try:
        sender = _IPCChannel(left)
        receiver = _IPCChannel(right)
        frames = [{"small": b"x" * 64}, {"larger": b"y" * 4096}]
        for frame in frames:
            sender.send_obj(frame)
            assert receiver.recv_obj() == frame
    finally:
        left.close()
        right.close()

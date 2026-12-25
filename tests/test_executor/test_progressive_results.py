import pytest

from toolregistry.executor._types import ExecutionContext
from toolregistry.executor._inline_backend import InlineBackend
from toolregistry.executor._thread_backend import ThreadBackend
from toolregistry.executor._async_backend import _AsyncBackend


@pytest.mark.parametrize("backend_type", [InlineBackend, ThreadBackend, _AsyncBackend])
def test_progressive_results(backend_type):
    def emit(_ctx: ExecutionContext):
        _ctx.report_progress(0.5, "working")
        _ctx.report_result("partial")
        return "final"

    async def emit_async(_ctx: ExecutionContext):
        return emit(_ctx)

    backend = backend_type()
    try:
        handle = backend.submit(
            emit_async if backend_type is _AsyncBackend else emit, {}
        )
        events = []
        handle.on_progress(events.append)
        assert handle.result(5) == "final"
        assert [(event.kind, event.detail) for event in events] == [
            ("progress", None),
            ("result", "partial"),
        ]
    finally:
        backend.shutdown()


def test_bounded_late_observation_and_listener_failure():
    ctx = ExecutionContext()
    for i in range(100):
        ctx.report_result(i)

    def fail(event):
        raise ValueError("observer")

    ctx._add_progress_listener(fail)
    events = []
    ctx._add_progress_listener(events.append)
    ctx.report_result(100)
    assert [event.detail for event in events] == list(range(36, 101))


def test_resident_progress_before_completion():
    import threading
    import time
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    def emit(_ctx):
        _ctx.report_result("partial")
        time.sleep(0.5)
        return "final"

    backend = _DirectResidentWorkerBackend({"emit": emit}, max_detached_workers=1)
    try:
        handle = backend._submit_registered("emit", {})
        received = threading.Event()
        events = []

        def observe(event):
            events.append(event.detail)
            received.set()

        handle.on_progress(observe)
        assert received.wait(10)
        assert handle.status().value == "running"
        assert handle.result(10) == "final"
        assert events == ["partial"]
    finally:
        backend.shutdown()


def test_process_progress_before_completion():
    import threading
    import time
    from toolregistry.executor._process_backend import ProcessPoolBackend

    def emit(_ctx):
        _ctx.report_result("partial")
        time.sleep(0.5)
        return "final"

    backend = ProcessPoolBackend(max_workers=1)
    try:
        handle = backend.submit(emit, {})
        received = threading.Event()
        events = []

        def observe(event):
            events.append(event.detail)
            received.set()

        handle.on_progress(observe)
        assert received.wait(10)
        assert handle.status().value == "running"
        assert handle.result(10) == "final"
        assert events == ["partial"]
    finally:
        backend.shutdown()


def test_unsubscribe():
    ctx = ExecutionContext()
    events = []
    unsubscribe = ctx._add_progress_listener(events.append)
    ctx.report_result(1)
    unsubscribe()
    unsubscribe()
    ctx.report_result(2)
    assert [event.detail for event in events] == [1]


@pytest.mark.parametrize("resident", [False, True])
def test_slow_consumer_terminal_order(resident):
    import time
    from toolregistry.executor._process_backend import ProcessPoolBackend
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    def emit(_ctx):
        time.sleep(0.2)
        for i in range(200):
            _ctx.report_result(i)
        return "done"

    backend = (
        _DirectResidentWorkerBackend({"emit": emit}, max_detached_workers=1)
        if resident
        else ProcessPoolBackend(max_workers=1)
    )
    try:
        handle = (
            backend._submit_registered("emit", {}, detached=True)
            if resident
            else backend.submit(emit, {})
        )
        events = []

        def observe(event):
            time.sleep(0.001)
            events.append(event.detail)

        handle.on_progress(observe)
        assert handle.result(15) == "done"
        assert events == list(range(200))
    finally:
        backend.shutdown()


@pytest.mark.parametrize("resident", [False, True])
def test_progress_then_worker_loss_and_recovery(resident, tmp_path):
    import os
    import time
    from concurrent.futures.process import BrokenProcessPool
    from toolregistry.executor._process_backend import ProcessPoolBackend
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    marker = tmp_path / "calls"

    def crash(_ctx):
        with marker.open("a") as f:
            f.write("once\n")
        _ctx.report_result("before crash")
        time.sleep(0.2)
        os._exit(7)

    def echo():
        return 42

    backend = (
        _DirectResidentWorkerBackend({"crash": crash, "echo": echo})
        if resident
        else ProcessPoolBackend(max_workers=1)
    )
    try:
        handle = (
            backend._submit_registered("crash", {})
            if resident
            else backend.submit(crash, {})
        )
        events = []
        handle.on_progress(events.append)
        with pytest.raises(BrokenProcessPool):
            handle.result(15)
        assert [event.detail for event in events] == ["before crash"]
        recovered = (
            backend._submit_registered("echo", {})
            if resident
            else backend.submit(echo, {})
        )
        assert recovered.result(15) == 42
        assert marker.read_text() == "once\n"
    finally:
        backend.shutdown()

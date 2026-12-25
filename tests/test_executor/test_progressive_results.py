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

    backend = _DirectResidentWorkerBackend({"emit": emit})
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

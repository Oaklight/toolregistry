"""Tests for executor value types."""

import pytest

from toolregistry.executor import (
    CancelledError,
    ExecutionContext,
    HandleStatus,
    ProgressReport,
)


class TestHandleStatus:
    def test_enum_values(self):
        assert HandleStatus.PENDING == "pending"
        assert HandleStatus.RUNNING == "running"
        assert HandleStatus.COMPLETED == "completed"
        assert HandleStatus.FAILED == "failed"
        assert HandleStatus.CANCELLED == "cancelled"

    def test_is_str_enum(self):
        assert isinstance(HandleStatus.PENDING, str)


class TestProgressReport:
    def test_defaults(self):
        r = ProgressReport()
        assert r.fraction is None
        assert r.message == ""
        assert r.detail is None

    def test_all_fields(self):
        r = ProgressReport(fraction=0.5, message="halfway", detail={"step": 3})
        assert r.fraction == 0.5
        assert r.message == "halfway"
        assert r.detail == {"step": 3}


class TestExecutionContext:
    def test_cancelled_starts_false(self):
        ctx = ExecutionContext()
        assert ctx.cancelled is False

    def test_request_cancel_sets_cancelled(self):
        ctx = ExecutionContext()
        ctx._request_cancel()
        assert ctx.cancelled is True

    def test_check_cancelled_noop_when_not_cancelled(self):
        ctx = ExecutionContext()
        ctx.check_cancelled()  # should not raise

    def test_check_cancelled_raises_when_cancelled(self):
        ctx = ExecutionContext()
        ctx._request_cancel()
        with pytest.raises(CancelledError):
            ctx.check_cancelled()

    def test_request_cancel_before_event_access(self):
        ctx = ExecutionContext()
        ctx._request_cancel()
        assert ctx._cancel_event.is_set()
        assert ctx._cancel_event.wait(timeout=1.0)

    def test_cancel_event_identity_and_wakeup(self):
        ctx = ExecutionContext()
        event = ctx._cancel_event
        assert ctx._cancel_event is event
        ctx._request_cancel()
        assert event.is_set()

    def test_cancel_event_external_set_is_observed(self):
        ctx = ExecutionContext()
        ctx._cancel_event.set()
        assert ctx.cancelled is True
        with pytest.raises(CancelledError):
            ctx.check_cancelled()

    def test_report_progress_calls_listeners(self):
        ctx = ExecutionContext()
        received = []
        ctx._add_progress_listener(lambda r: received.append(r))
        ctx.report_progress(fraction=0.5, message="half done")
        assert len(received) == 1
        assert received[0].fraction == 0.5
        assert received[0].message == "half done"

    def test_report_progress_noop_without_listeners(self):
        ctx = ExecutionContext()
        ctx.report_progress(fraction=0.1)  # should not raise

    def test_multiple_listeners(self):
        ctx = ExecutionContext()
        a, b = [], []
        ctx._add_progress_listener(lambda r: a.append(r))
        ctx._add_progress_listener(lambda r: b.append(r))
        ctx.report_progress(message="test")
        assert len(a) == 1
        assert len(b) == 1

    def test_reentrant_listener_addition_keeps_order(self):
        ctx = ExecutionContext()
        events = []

        def first(event):
            events.append(("first", event.detail))
            if event.detail == 1:
                ctx._add_progress_listener(
                    lambda item: events.append(("second", item.detail))
                )

        ctx._add_progress_listener(first)
        ctx.report_result(1)
        ctx.report_result(2)
        assert events == [
            ("first", 1),
            ("second", 1),
            ("first", 2),
            ("second", 2),
        ]

    def test_reentrant_emit_keeps_history_order(self):
        ctx = ExecutionContext()
        seen = []
        fired = False

        def observer(event):
            nonlocal fired
            seen.append(event.detail)
            if event.detail == 0 and not fired:
                fired = True
                ctx.report_result(1)

        ctx._add_progress_listener(observer)
        ctx.report_result(0)
        assert seen == [0, 1]
        late = []
        ctx._add_progress_listener(late.append)
        assert [event.detail for event in late] == [0, 1]

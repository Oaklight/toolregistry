"""``_ctx`` injection works on every registry entry point."""

import asyncio
import json
import threading

import pytest

from toolregistry import ToolRegistry
from toolregistry.executor import ExecutionContext, InlineBackend


def _sync_tool(x: int, _ctx: ExecutionContext) -> str:
    """Report whether a context arrived."""
    return f"x={x} ctx={isinstance(_ctx, ExecutionContext)}"


async def _async_tool(x: int, _ctx: ExecutionContext) -> str:
    """Async variant."""
    return f"x={x} ctx={isinstance(_ctx, ExecutionContext)}"


def _progress_tool(n: int, _ctx: ExecutionContext) -> int:
    """Report progress ``n`` times, stopping early when cancelled."""
    for i in range(n):
        _ctx.report_progress(fraction=(i + 1) / n, message=f"step {i + 1}")
    return n


def _plain_tool(x: int) -> int:
    """A tool without ``_ctx``."""
    return x


def _make_registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(_sync_tool)
    reg.register(_async_tool)
    reg.register(_progress_tool)
    reg.register(_plain_tool)
    return reg


def _tool_call(name: str, args: dict, call_id: str = "c1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


class TestSchema:
    def test_ctx_is_not_published(self):
        reg = _make_registry()
        for name in ("_sync_tool", "_async_tool", "_progress_tool"):
            tool = reg.get_tool(name)
            assert "_ctx" not in tool.parameters.get("properties", {})
            assert "_ctx" not in tool.parameters.get("required", [])

    def test_positional_names_skip_ctx(self):
        reg = _make_registry()
        wrapper = reg.get_tool("_sync_tool").callable
        assert wrapper.params == ["x"]


class TestSingleCallPaths:
    @pytest.mark.parametrize("mode", [None, "thread", "process"])
    def test_invoke(self, mode):
        reg = _make_registry()
        result = reg.invoke("_sync_tool", {"x": 1}, execution_mode=mode)
        assert result.result == "x=1 ctx=True"

    def test_invoke_async_tool(self):
        reg = _make_registry()
        result = reg.invoke("_async_tool", {"x": 1})
        assert result.result == "x=1 ctx=True"

    @pytest.mark.parametrize("name", ["_sync_tool", "_async_tool"])
    def test_ainvoke(self, name):
        reg = _make_registry()
        result = asyncio.run(reg.ainvoke(name, {"x": 2}))
        assert result.result == "x=2 ctx=True"

    def test_invoke_raw(self):
        reg = _make_registry()
        assert reg._invoke_raw("_sync_tool", {"x": 3}) == "x=3 ctx=True"

    def test_aexecute_tool_calls(self):
        reg = _make_registry()
        res = asyncio.run(
            reg.aexecute_tool_calls([_tool_call("_async_tool", {"x": 4})])
        )
        assert res["c1"].result == "x=4 ctx=True"

    def test_execute_tool_calls_still_works(self):
        reg = _make_registry()
        res = reg.execute_tool_calls([_tool_call("_sync_tool", {"x": 5})])
        assert res["c1"].result == "x=5 ctx=True"

    def test_direct_tool_run(self):
        reg = _make_registry()
        assert reg.get_tool("_sync_tool").run({"x": 6}) == "x=6 ctx=True"

    def test_caller_cannot_spoof_ctx(self):
        reg = _make_registry()
        result = reg.invoke("_sync_tool", {"x": 1, "_ctx": "evil"})
        assert result.result == "x=1 ctx=True"

    def test_tool_without_ctx_unchanged(self):
        reg = _make_registry()
        ctx = ExecutionContext()
        assert reg.invoke("_plain_tool", {"x": 7}, context=ctx).result == "7"
        assert (
            asyncio.run(reg.ainvoke("_plain_tool", {"x": 8}, context=ctx)).result == "8"
        )


class TestCallerContext:
    def test_progress_reaches_listener_before_start(self):
        reg = _make_registry()
        ctx = ExecutionContext()
        seen = []
        ctx._add_progress_listener(seen.append)
        reg.invoke("_progress_tool", {"n": 3}, context=ctx)
        assert [r.message for r in seen] == ["step 1", "step 2", "step 3"]

    def test_progress_async_inline(self):
        reg = _make_registry()
        ctx = ExecutionContext()
        seen = []
        ctx._add_progress_listener(seen.append)
        result = asyncio.run(reg.ainvoke("_progress_tool", {"n": 2}, context=ctx))
        assert result.result == "2"
        assert len(seen) == 2

    def test_context_is_the_one_the_tool_sees(self):
        got = []

        def probe(_ctx: ExecutionContext) -> str:
            """Record the context."""
            got.append(_ctx)
            return "ok"

        reg = ToolRegistry()
        reg.register(probe)
        ctx = ExecutionContext()
        reg.invoke("probe", {}, context=ctx)
        assert got == [ctx]

    def test_process_backend_ignores_supplied_context(self):
        reg = _make_registry()
        ctx = ExecutionContext()
        result = reg.invoke(
            "_sync_tool", {"x": 1}, execution_mode="process", context=ctx
        )
        assert result.result == "x=1 ctx=True"


class TestInlineHandle:
    def test_cancel_while_running_reaches_tool(self):
        started = threading.Event()
        seen = {}

        def waiter(_ctx: ExecutionContext) -> str:
            started.set()
            seen["cancelled"] = _ctx._cancel_event.wait(timeout=5)
            return "done"

        handle = InlineBackend().submit(waiter, {})
        t = threading.Thread(target=handle.result)
        t.start()
        assert started.wait(5)
        assert handle.cancel() is True
        t.join(5)
        assert seen["cancelled"] is True

    def test_cancel_running_without_ctx_is_refused(self):
        started = threading.Event()
        release = threading.Event()

        def waiter() -> str:
            started.set()
            release.wait(5)
            return "done"

        handle = InlineBackend().submit(waiter, {})
        t = threading.Thread(target=handle.result)
        t.start()
        assert started.wait(5)
        assert handle.cancel() is False
        release.set()
        t.join(5)

    def test_on_progress_forwarded(self):
        def tool(_ctx: ExecutionContext) -> str:
            _ctx.report_progress(0.5, "half")
            return "x"

        handle = InlineBackend().submit(tool, {})
        seen = []
        handle.on_progress(seen.append)
        handle.result()
        assert [r.message for r in seen] == ["half"]

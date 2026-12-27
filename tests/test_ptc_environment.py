"""V5 cross-environment PTC composition, value boundary and nested-call tests."""

from __future__ import annotations

import threading
import time
import venv
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from toolregistry import (
    PermissionPolicy,
    PermissionResult,
    PermissionRule,
    ToolRegistry,
)
from toolregistry.api import ExecutionEngine
from toolregistry.environment import (
    DiscoveryResult,
    discover,
    register_discovered_tools,
    select_tools,
)
from toolregistry.executor._environment_worker import (
    MAX_FRAME_BYTES,
    EnvironmentTarget,
    EnvironmentWorker,
)
from toolregistry.executor._execution_scope import (
    ENVIRONMENT_LEAF_SLOT,
    ExecutionScope,
    NestedWaitDeadlockError,
    current_scope,
    retained_state_count,
)
from toolregistry.executor._protocol import ExecutionHandle
from toolregistry.executor._types import (
    CancelledError,
    ExecutionContext,
    HandleStatus,
)
from toolregistry.runtimes import PTC_TOOL_NAME
from toolregistry.runtimes._ptc_values import (
    CODECELL_MAX_TOOL_VALUE_BYTES,
    TARGET_MAX_FRAME_BYTES,
    PtcValueError,
    ScopedEnvironmentHandle,
    bind_environment_submission,
    validate_environment_arguments,
    validate_environment_result,
)

_FIXTURE_SOURCE = '''
"""Fixture tools for cross-environment PTC tests (no SDK import)."""
from typing import Any

import os
import time

import dep


def version() -> str:
    """Return the conflicting dependency version."""
    return dep.VERSION


def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


def combine(a: int, b: int) -> int:
    """Combine values using the conflicting dependency."""
    return int(dep.VERSION) * 100 + a * 10 + b


def echo(value: Any) -> Any:
    """Echo one value under the strict JSON contract."""
    return value


def big_result(size: int) -> str:
    """Return a large string result."""
    return "x" * size


def mark(marker: str, value: str) -> str:
    """Append one line to marker and return value."""
    with open(marker, "a") as handle:
        handle.write(value + "\\n")
    return value


def side_effect(marker: str, seconds: float = 5.0) -> str:
    """Write marker once then block without responding to cancellation."""
    with open(marker, "a") as handle:
        handle.write("once\\n")
    time.sleep(seconds)
    return "finished"


def slow_coop(_ctx, marker: str = "", seconds: float = 5.0) -> str:
    """Write marker, then cooperate with cancellation until done."""
    if marker:
        with open(marker, "a") as handle:
            handle.write("start\\n")
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _ctx.check_cancelled()
        time.sleep(0.01)
    if marker:
        with open(marker, "a") as handle:
            handle.write("done\\n")
    return "coop-done"


def wait_gate(
    _ctx, gate: str, marker: str = "", seconds: float = 5.0
) -> str:
    """Wait for a gate file while cooperating with cancellation."""
    if marker:
        with open(marker, "a") as handle:
            handle.write("start\\n")
    end = time.monotonic() + seconds
    while not os.path.exists(gate):
        _ctx.check_cancelled()
        if time.monotonic() >= end:
            break
        time.sleep(0.01)
    if marker:
        with open(marker, "a") as handle:
            handle.write("done\\n")
    return "released"
'''

_ALL_TOOLS = (
    "version",
    "add",
    "combine",
    "echo",
    "big_result",
    "mark",
    "side_effect",
    "slow_coop",
    "wait_gate",
)


@dataclass(frozen=True)
class _TargetEnv:
    python: str
    prefix: str
    discovery: DiscoveryResult


@pytest.fixture(scope="module")
def target_envs(tmp_path_factory):
    envs: list[_TargetEnv] = []
    for index, version in enumerate(("1", "2"), start=1):
        root = tmp_path_factory.mktemp(f"v5-env-{index}")
        venv_dir = root / "venv"
        venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
        python = str(venv_dir / "bin" / "python")
        import subprocess

        purelib = subprocess.check_output(
            [
                python,
                "-I",
                "-c",
                "import sysconfig; print(sysconfig.get_paths()['purelib'])",
            ],
            text=True,
        ).strip()
        pure = Path(purelib)
        (pure / "dep.py").write_text(f'VERSION = "{version}"\n', encoding="utf-8")
        package = pure / "v5_pkg"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "tools.py").write_text(_FIXTURE_SOURCE, encoding="utf-8")
        worker = EnvironmentWorker(python, generation_id="gen-1")
        worker.start()
        try:
            result = discover(worker, "v5_pkg.tools")
        finally:
            worker.close(wait=True)
        assert not result.errors
        assert {tool.name for tool in result.tools} >= set(_ALL_TOOLS)
        envs.append(_TargetEnv(python, str(venv_dir), result))
    return tuple(envs)


@pytest.fixture
def engine_factory():
    engines: list[ExecutionEngine] = []

    def make(**kwargs: Any) -> ExecutionEngine:
        engine = ExecutionEngine(**kwargs)
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        try:
            engine.shutdown(wait=False)
        except BaseException:
            pass


@pytest.fixture
def registry_factory(target_envs, engine_factory):
    def make(
        selection: tuple[str, ...] | list[str],
        *,
        engine: ExecutionEngine | None = None,
        env_count: int = 2,
        namespaces: tuple[str, ...] | None = None,
        max_workers: int = 1,
    ) -> tuple[ToolRegistry, ExecutionEngine]:
        eng = engine if engine is not None else engine_factory()
        registry = ToolRegistry(engine=eng)
        count = min(env_count, len(target_envs))
        if namespaces is None:
            namespaces = tuple(chr(ord("a") + i) for i in range(count))
        for index in range(count):
            env = target_envs[index]
            tools = select_tools(env.discovery, selected=list(selection))
            register_discovered_tools(
                registry,
                eng,
                tools,
                environment_id=f"env-{index + 1}",
                generation_id="gen-1",
                interpreter=env.python,
                module="v5_pkg.tools",
                selection=list(selection),
                namespace=namespaces[index],
                max_workers=max_workers,
            )
        return registry, eng

    return make


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _FakeHandle(ExecutionHandle):
    """Minimal host-side handle used by boundary unit tests."""

    def __init__(
        self,
        value: Any = None,
        *,
        error: BaseException | None = None,
        cancelled: threading.Event | None = None,
    ) -> None:
        self._value = value
        self._error = error
        self._exec_id = "fake-1"
        self._cancelled = cancelled
        self.cancel_calls = 0

    @property
    def execution_id(self) -> str:
        return self._exec_id

    def cancel(self) -> bool:
        self.cancel_calls += 1
        if self._cancelled is not None:
            self._cancelled.set()
        return True

    def status(self) -> HandleStatus:
        return HandleStatus.COMPLETED

    def result(self, timeout: float | None = None) -> Any:
        if self._error is not None:
            raise self._error
        return self._value

    async def result_async(self, timeout: float | None = None) -> Any:
        return self.result(timeout)

    def on_progress(self, callback):
        return None


# ---------------------------------------------------------------------------
# Core composition and host-side boundary
# ---------------------------------------------------------------------------


def test_compose_conflicting_packages_in_one_program(registry_factory) -> None:
    registry, _engine = registry_factory(("version", "combine", "echo"))
    registry.enable_logging()
    registry.ptc.enable(timeout=15)
    tool = registry.get_tool(PTC_TOOL_NAME)
    code = (
        "va = a_version()\n"
        "vb = b_version()\n"
        "ca = a_combine(a=1, b=2)\n"
        "cb = b_combine(a=1, b=2)\n"
        "chained = b_echo(value={'from_a': va, 'numbers': [ca, cb]})\n"
        "print(f'{va}:{vb}:{ca}:{cb}:{chained}')\n"
    )
    result = tool.run({"code": code})
    assert "1:2:112:212:" in result
    assert "'from_a': '1'" in result
    invocation_id = registry.ptc.last_invocation_id
    assert invocation_id is not None and invocation_id.startswith("tr_ptc_")
    entries = registry.get_execution_log().get_entries(invocation_id=invocation_id)
    assert {entry.tool_name for entry in entries} == {
        "a-version",
        "b-version",
        "a-combine",
        "b-combine",
        "b-echo",
    }


def test_embedded_fast_path_and_target_value_rejection(registry_factory) -> None:
    registry, _engine = registry_factory(("echo",))
    calls: list[Any] = []

    def make_dt() -> datetime:
        """Return a tagged datetime value."""
        return datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def show_type(value: Any) -> str:
        """Return the runtime type name."""
        calls.append(value)
        return type(value).__name__

    registry.register(make_dt)
    registry.register(show_type)
    registry.ptc.enable(timeout=15)
    tool = registry.get_tool(PTC_TOOL_NAME)
    code = (
        "v = make_dt()\n"
        "print('embedded', show_type(value=v))\n"
        "print('embedded-set', show_type(value={1, 2}))\n"
        "try:\n"
        "    a_echo(value={'nested': [v]})\n"
        "except ToolError as exc:\n"
        "    print('tagged', exc.error_type, exc.message)\n"
        "try:\n"
        "    a_echo(value={1, 2})\n"
        "except ToolError as exc:\n"
        "    print('set', exc.error_type, exc.message)\n"
        "try:\n"
        "    a_echo(value={'bad': float('nan')})\n"
        "except ToolError as exc:\n"
        "    print('nan', exc.error_type, exc.message)\n"
        "print('still-works', a_echo(value={'ok': 1}))\n"
    )
    result = tool.run({"code": code})
    assert "embedded datetime" in result
    assert "embedded-set set" in result
    assert "tagged PtcValueError" in result
    assert "$.value.nested[0]" in result
    assert "not rewritten" in result
    assert "set PtcValueError" in result
    assert "$.value" in result
    assert "nan PtcValueError" in result
    assert "$.value.bad" in result
    assert "non-finite" in result
    assert "still-works {'ok': 1}" in result
    assert [type(value).__name__ for value in calls] == ["datetime", "set"]


def test_ptc_target_access_checks_logged_host_side(registry_factory) -> None:
    registry, _engine = registry_factory(("version",))
    registry.enable_logging()
    registry.set_permission_policy(
        PermissionPolicy(
            rules=[
                PermissionRule(
                    name="allow-not-b",
                    match=lambda tool, _params: tool.name != "b-version",
                    result=PermissionResult.ALLOW,
                )
            ],
            fallback=PermissionResult.DENY,
        )
    )
    registry.ptc.enable(timeout=15)
    tool = registry.get_tool(PTC_TOOL_NAME)
    code = (
        "print('a', a_version())\n"
        "try:\n"
        "    b_version()\n"
        "except ToolError as exc:\n"
        "    print('denied', exc.error_type, exc.message)\n"
    )
    result = tool.run({"code": code})
    assert "a 1" in result
    assert "denied PermissionError" in result
    assert "denied by permission policy" in result
    invocation_id = registry.ptc.last_invocation_id
    entries = registry.get_execution_log().get_entries(invocation_id=invocation_id)
    by_name = {entry.tool_name: entry for entry in entries}
    assert "b-version" in by_name
    assert by_name["b-version"].error is not None
    assert "Denied by permission policy" in by_name["b-version"].error


def test_real_call_propagates_ancestry_and_remaining_deadline(
    registry_factory,
) -> None:
    registry, engine = registry_factory(("version",))
    captured: list[dict[str, Any]] = []
    original = engine._submit_environment

    def spy(target: EnvironmentTarget, arguments: dict[str, Any], **options: Any):
        captured.append(
            {
                "target": target,
                "arguments": dict(arguments),
                "options": dict(options),
            }
        )
        return original(target, arguments, **options)

    engine._submit_environment = spy  # type: ignore[method-assign]
    registry.ptc.enable(timeout=10)
    tool = registry.get_tool(PTC_TOOL_NAME)
    result = tool.run({"code": "print(a_version())"})
    assert result.strip() == "1"
    invocation_id = registry.ptc.last_invocation_id
    assert invocation_id is not None
    assert len(captured) == 1
    call = captured[0]
    options = call["options"]
    assert options["execution_id"].startswith(f"{invocation_id}.")
    assert options["execution_id"] != invocation_id
    for key in ("timeout", "execution_timeout", "queue_timeout"):
        value = options[key]
        assert isinstance(value, (int, float)) and not isinstance(value, bool)
        assert 0 < value <= 10
    assert options["execution_timeout"] <= options["timeout"] + 1e-6


def test_embedded_tool_receives_scope_and_deadline(registry_factory) -> None:
    registry, _engine = registry_factory(("version",))
    seen: dict[str, Any] = {}

    def inspect_scope(_ctx: ExecutionContext) -> str:
        """Record active scope and context cancellation."""
        scope = current_scope()
        seen["scope"] = scope
        seen["ancestry"] = scope.ancestry if scope is not None else None
        seen["deadline"] = scope.deadline if scope is not None else None
        seen["remaining"] = scope.remaining_timeout() if scope is not None else None
        seen["ctx"] = _ctx
        return "ok"

    registry.register(inspect_scope)
    registry.ptc.enable(timeout=10)
    result = registry.get_tool(PTC_TOOL_NAME).run({"code": "print(inspect_scope())"})
    assert result.strip() == "ok"
    scope = seen["scope"]
    assert isinstance(scope, ExecutionScope)
    assert scope.in_ptc is True
    assert seen["ancestry"] is not None and len(seen["ancestry"]) == 2
    assert seen["ancestry"][0] == registry.ptc.last_invocation_id
    assert seen["deadline"] is not None
    assert 0 < seen["remaining"] <= 10
    assert isinstance(seen["ctx"], ExecutionContext)


# ---------------------------------------------------------------------------
# Nested-call deadlock rejection, recursion, capacity one
# ---------------------------------------------------------------------------


def test_recursive_ptc_rejected_before_enqueue(registry_factory) -> None:
    registry, _engine = registry_factory(("version",))

    def call_ptc_direct() -> str:
        """Call PtcTool.run from inside PTC."""
        return registry.get_tool(PTC_TOOL_NAME).run({"code": "print('INNER_DIRECT')"})

    def call_ptc_raw() -> str:
        """Call registry._invoke_raw(PTC_TOOL_NAME) from inside PTC."""
        return registry._invoke_raw(PTC_TOOL_NAME, {"code": "print('INNER_RAW')"})

    def call_ptc_invoke() -> str:
        """Call registry.invoke(PTC_TOOL_NAME) from inside PTC."""
        result = registry.invoke(PTC_TOOL_NAME, {"code": "print('INNER_INVOKE')"})
        return getattr(result, "message", str(result))

    registry.register(call_ptc_direct)
    registry.register(call_ptc_raw)
    registry.register(call_ptc_invoke)
    registry.ptc.enable(timeout=15)
    code = (
        "try:\n"
        "    call_ptc_direct()\n"
        "except ToolError as exc:\n"
        "    print('direct', exc.error_type)\n"
        "try:\n"
        "    call_ptc_raw()\n"
        "except ToolError as exc:\n"
        "    print('raw', exc.error_type)\n"
        "print('invoke', call_ptc_invoke())\n"
        "print('after', a_version())\n"
    )
    result = registry.get_tool(PTC_TOOL_NAME).run({"code": code})
    assert "direct RecursivePtcError" in result
    assert "raw RecursivePtcError" in result
    assert "invoke RecursivePtcError" in result
    assert "after 1" in result
    assert "INNER_DIRECT" not in result
    assert "INNER_RAW" not in result
    assert "INNER_INVOKE" not in result


def test_nested_wait_holding_required_slot_rejected_before_enqueue() -> None:
    calls: list[dict[str, Any]] = []

    def environment(kwargs: dict[str, Any], **options: Any) -> _FakeHandle:
        calls.append({"kwargs": dict(kwargs), "options": dict(options)})
        return _FakeHandle({"ok": True})

    root = ExecutionScope(
        execution_id="root",
        deadline=time.monotonic() + 5,
        in_ptc=True,
        ptc_invocation_id="root",
    )
    child = root.child_for_call("a-echo")
    submit = bind_environment_submission(environment, "a-echo")
    with child.activate(), child.hold_slot(ENVIRONMENT_LEAF_SLOT):
        with pytest.raises(NestedWaitDeadlockError, match="before enqueue"):
            submit({"value": 1}, execution_id="old", timeout=5.0)
    assert calls == []

    # The same call is admitted once the required slot is not held.
    with child.activate():
        handle = submit({"value": 1}, execution_id="old", timeout=5.0)
        assert isinstance(handle, ScopedEnvironmentHandle)
        assert handle.result() == {"ok": True}
    assert len(calls) == 1


def test_ptc_orchestration_holds_no_leaf_slot_capacity_one(
    registry_factory, engine_factory, tmp_path: Path
) -> None:
    # V4 global environment budget: one worker across both environments.
    engine = engine_factory(max_environment_workers=1)
    registry, kept_engine = registry_factory(
        ("version", "wait_gate"),
        engine=engine,
        env_count=2,
        namespaces=("a", "b"),
    )
    registry.ptc.enable(timeout=15)
    busy_marker = tmp_path / "busy.marker"
    gate = tmp_path / "gate"
    busy_result: list[Any] = []

    def occupy_worker() -> None:
        busy_result.append(
            registry.invoke(
                "a-wait_gate",
                {
                    "gate": str(gate),
                    "marker": str(busy_marker),
                    "seconds": 5.0,
                },
            )
        )

    worker_thread = threading.Thread(target=occupy_worker)
    worker_thread.start()
    try:
        assert _wait_until(busy_marker.exists, timeout=5)
        assert kept_engine.environment_budget.used_workers == 1

        def release_gate() -> None:
            time.sleep(0.25)
            gate.write_text("go", encoding="utf-8")

        timer = threading.Thread(target=release_gate)
        timer.start()
        try:
            code = "va = a_version()\nvb = b_version()\nprint('composed', va, vb)\n"
            started = time.monotonic()
            result = registry.get_tool(PTC_TOOL_NAME).run({"code": code})
            elapsed = time.monotonic() - started
        finally:
            timer.join(timeout=5)
        assert "composed 1 2" in result
        assert elapsed < 5.0
    finally:
        worker_thread.join(timeout=10)
    assert worker_thread.is_alive() is False
    assert busy_result and busy_result[0].result.strip() == "released"
    # PTC code calls above did not replay the saturated leaf.
    assert busy_marker.read_text(encoding="utf-8").splitlines() == [
        "start",
        "done",
    ]


def test_ptc_orchestration_holds_no_environment_budget_slot(
    registry_factory, engine_factory
) -> None:
    engine = engine_factory(max_environment_workers=1)
    registry, kept_engine = registry_factory(("version",), engine=engine, env_count=1)
    entered = threading.Event()
    release = threading.Event()

    def hold() -> str:
        """Hold the PTC execution without touching an environment leaf."""
        entered.set()
        release.wait(5)
        return "held"

    registry.register(hold)
    registry.ptc.enable(timeout=10)
    outputs: list[str] = []

    def run_ptc() -> None:
        outputs.append(
            registry.get_tool(PTC_TOOL_NAME).run({"code": "print(hold(), a_version())"})
        )

    thread = threading.Thread(target=run_ptc)
    thread.start()
    try:
        assert entered.wait(5)
        assert kept_engine.environment_budget.used_workers == 0
        assert kept_engine.environment_budget.snapshot()["by_environment"] == {}
        release.set()
        thread.join(timeout=10)
    finally:
        release.set()
        if thread.is_alive():
            thread.join(timeout=1)
    assert thread.is_alive() is False
    assert outputs and "held 1" in outputs[0]


def test_capacity_one_saturated_nested_call_times_out_bounded(
    registry_factory, engine_factory, tmp_path: Path
) -> None:
    engine = engine_factory(max_environment_workers=1)
    registry, kept_engine = registry_factory(
        ("version", "wait_gate"),
        engine=engine,
        env_count=2,
        namespaces=("a", "b"),
    )
    registry.ptc.enable(timeout=1.5)
    busy_marker = tmp_path / "busy.marker"
    gate = tmp_path / "gate"
    busy_result: list[Any] = []

    def occupy_worker() -> None:
        busy_result.append(
            registry.invoke(
                "a-wait_gate",
                {
                    "gate": str(gate),
                    "marker": str(busy_marker),
                    "seconds": 5.0,
                },
            )
        )

    worker_thread = threading.Thread(target=occupy_worker)
    worker_thread.start()
    try:
        assert _wait_until(busy_marker.exists, timeout=5)
        assert kept_engine.environment_budget.used_workers == 1
        started = time.monotonic()
        result = registry.get_tool(PTC_TOOL_NAME).run({"code": "b_version()"})
        elapsed = time.monotonic() - started
        assert "timed out" in result or "TimeoutError" in result
        assert "b_version" in result
        assert elapsed < 5.0
        gate.write_text("go", encoding="utf-8")
    finally:
        gate.write_text("go", encoding="utf-8")
        worker_thread.join(timeout=10)
    assert worker_thread.is_alive() is False
    assert busy_result and busy_result[0].result.strip() == "released"
    assert busy_marker.read_text(encoding="utf-8").splitlines() == [
        "start",
        "done",
    ]


def test_ptc_outer_cancellation_cancels_leaf_and_returns_cancelled(
    registry_factory, tmp_path: Path
) -> None:
    registry, _engine = registry_factory(("slow_coop",))
    registry.ptc.enable(timeout=15)
    marker = tmp_path / "cancel.marker"
    ctx = ExecutionContext()
    results: list[Any] = []

    def run_ptc() -> None:
        results.append(
            registry.invoke(
                PTC_TOOL_NAME,
                {"code": (f"print(a_slow_coop(marker={str(marker)!r}, seconds=5.0))")},
                context=ctx,
            )
        )

    thread = threading.Thread(target=run_ptc)
    thread.start()
    try:
        assert _wait_until(
            lambda: marker.exists() and "start" in marker.read_text(encoding="utf-8"),
            timeout=5,
        )
        ctx._request_cancel()
        thread.join(timeout=5)
    finally:
        if thread.is_alive():
            thread.join(timeout=1)
    assert thread.is_alive() is False
    assert results
    outcome = results[0]
    text = str(getattr(outcome, "result", outcome))
    assert "Error: execution cancelled" in text
    assert "coop-done" not in text
    assert marker.read_text(encoding="utf-8").splitlines() == ["start"]
    # Cancellation or shutdown leaves no retained PTC host scope behind.
    assert _wait_until(lambda: retained_state_count() == 0, timeout=3)


def test_ptc_timeout_during_side_effect_retains_handle_and_no_replay(
    registry_factory, tmp_path: Path
) -> None:
    registry, _engine = registry_factory(("version", "side_effect"))
    assert registry.invoke("a-version", {}).result == "1"
    registry.ptc.enable(timeout=1.5)
    marker = tmp_path / "side_effect.marker"
    code = f"a_side_effect(marker={str(marker)!r}, seconds=5.0)"
    started = time.monotonic()
    result = registry.get_tool(PTC_TOOL_NAME).run({"code": code})
    elapsed = time.monotonic() - started
    assert "Error: execution timed out" in result
    assert elapsed < 4.5
    assert marker.read_text(encoding="utf-8").splitlines() == ["once"]
    # The abandoned leaf handle is still retained until the worker call's
    # actual cleanup; it is never dropped early or replayed.
    assert retained_state_count() >= 1
    assert _wait_until(lambda: retained_state_count() == 0, timeout=5)
    assert marker.read_text(encoding="utf-8").splitlines() == ["once"]
    # The environment group replaces the retired worker on demand.
    follow_up = registry.invoke("a-version", {})
    assert follow_up.result == "1"
    assert marker.read_text(encoding="utf-8").splitlines() == ["once"]


def test_target_result_above_codecell_limit_rejected_explicitly(
    registry_factory,
) -> None:
    registry, _engine = registry_factory(("big_result", "echo"))
    registry.ptc.enable(timeout=15)
    size = CODECELL_MAX_TOOL_VALUE_BYTES + 5000
    code = (
        f"try:\n"
        f"    a_big_result(size={size})\n"
        f"except ToolError as exc:\n"
        f"    print('big', exc.error_type, exc.message)\n"
        f"print('small', len(a_big_result(size=10)))\n"
    )
    result = registry.get_tool(PTC_TOOL_NAME).run({"code": code})
    assert "big PtcValueError" in result
    assert "1048576" in result
    assert "small 10" in result


def test_codecell_admission_defaults_and_unsafe_ptc_tool(registry_factory) -> None:
    codecell = pytest.importorskip("codecell")
    from codecell.runtime._admission import AdmissionConfig

    config = AdmissionConfig()
    assert config.max_concurrent == 4
    assert config.max_queued == 0
    registry, _engine = registry_factory(("version",))
    registry.ptc.enable(timeout=10)
    tool = registry.get_tool(PTC_TOOL_NAME)
    assert tool.metadata.is_concurrency_safe is False
    assert tool.metadata.natural_backend == "inline"
    assert codecell.MAX_TOOL_VALUE_BYTES == CODECELL_MAX_TOOL_VALUE_BYTES


# ---------------------------------------------------------------------------
# Handle and value boundary unit tests
# ---------------------------------------------------------------------------


def test_submission_without_scope_preserves_fast_path() -> None:
    sentinel = _FakeHandle({"raw": True})
    seen: list[dict[str, Any]] = []

    def environment(kwargs: dict[str, Any], **options: Any) -> _FakeHandle:
        seen.append({"kwargs": dict(kwargs), "options": dict(options)})
        return sentinel

    submit = bind_environment_submission(environment, "a-echo")
    value = {"x": 1}
    handle = submit(value, execution_id="exec-1", timeout=5.0)
    assert handle is sentinel
    assert seen[0]["options"] == {"execution_id": "exec-1", "timeout": 5.0}


def test_scoped_handle_options_ancestry_cancel_and_retention() -> None:
    captured: list[dict[str, Any]] = []
    cancelled = threading.Event()
    inner = _FakeHandle({"ok": 1}, cancelled=cancelled)

    def environment(kwargs: dict[str, Any], **options: Any) -> _FakeHandle:
        captured.append({"kwargs": dict(kwargs), "options": dict(options)})
        return inner

    root = ExecutionScope(
        execution_id="tr_ptc_root",
        deadline=time.monotonic() + 5,
        in_ptc=True,
        ptc_invocation_id="tr_ptc_root",
    )
    child = root.child_for_call("a-echo")
    submit = bind_environment_submission(environment, "a-echo")
    scope_ctx = ExecutionContext()
    with child.activate():
        root.register_context(scope_ctx)
        handle = submit({"x": 1}, execution_id="old-id", timeout=30)
        assert isinstance(handle, ScopedEnvironmentHandle)
        opts = captured[0]["options"]
        assert opts["execution_id"] == child.execution_id
        assert opts["execution_id"].startswith("tr_ptc_root.")
        assert 0 < opts["timeout"] <= 5
        assert 0 < opts["execution_timeout"] <= 5
        assert 0 < opts["queue_timeout"] <= 5
        assert handle.ancestry == child.ancestry
        assert handle.parent_execution_id == "tr_ptc_root"
        assert handle.ptc_invocation_id == "tr_ptc_root"
        assert handle.status() is HandleStatus.COMPLETED
        # Cancellation propagates to the leaf handle and registered context.
        root.request_cancel("parent execution cancelled")
        assert cancelled.is_set()
        assert scope_ctx.cancelled is True
        assert root.cancelled is True
        with pytest.raises(CancelledError):
            submit({"x": 1}, execution_id="old-id", timeout=30)
        assert len(captured) == 1
        assert handle.result() == {"ok": 1}
    assert root.has_inflight() is False


def test_scoped_handle_cancelled_before_and_expired_rejected_before_enqueue() -> None:
    calls: list[Any] = []

    def environment(kwargs: dict[str, Any], **options: Any) -> _FakeHandle:
        calls.append((kwargs, options))
        return _FakeHandle(1)

    submit = bind_environment_submission(environment, "a-echo")

    cancelled_root = ExecutionScope(execution_id="cancel-root", in_ptc=True)
    cancelled_root.request_cancel("cancelled")
    with cancelled_root.activate():
        with pytest.raises(CancelledError, match="cancelled"):
            submit({"value": 1})

    expired = ExecutionScope(
        execution_id="expired-root",
        deadline=time.monotonic() - 1,
        in_ptc=True,
    )
    with expired.activate():
        with pytest.raises(TimeoutError):
            submit({"value": 1})
    assert calls == []


def test_scoped_handle_retains_until_inner_future_cleanup() -> None:
    from concurrent.futures import Future

    class _FutureHandle(_FakeHandle):
        def __init__(self) -> None:
            super().__init__({"done": True})
            self._future: Future = Future()

    inner = _FutureHandle()
    root = ExecutionScope(
        execution_id="retain-root",
        deadline=time.monotonic() + 5,
        in_ptc=True,
    )
    child = root.child_for_call("a-echo")
    with child.activate():
        handle = ScopedEnvironmentHandle(inner, child, "a-echo")
        assert root.has_inflight() is True
        # A host wait returning early must not release while the underlying
        # environment future is still pending.
        assert handle.result() == {"done": True}
        assert root.has_inflight() is True
        inner._future.set_result({"done": True})
        assert root.has_inflight() is False


@pytest.mark.parametrize(
    "value, path",
    [
        (datetime(2024, 1, 1), "$.value"),
        (date(2024, 1, 1), "$.value"),
        (dt_time(1, 2, 3), "$.value"),
        (timedelta(seconds=1), "$.value"),
        (Decimal("1.5"), "$.value"),
        (UUID("12345678-1234-5678-1234-567812345678"), "$.value"),
        (Path("/tmp/x"), "$.value"),
        ({1, 2}, "$.value"),
        (frozenset({1}), "$.value"),
        (b"abc", "$.value"),
        (bytearray(b"abc"), "$.value"),
    ],
)
def test_codecell_tagged_arguments_rejected_with_path(value: Any, path: str) -> None:
    with pytest.raises(PtcValueError) as exc_info:
        validate_environment_arguments("a-echo", {"value": value})
    assert exc_info.value.path == path
    assert "not rewritten" in str(exc_info.value)
    assert type(value).__name__ in str(exc_info.value)


def test_strict_target_value_contract_rejections() -> None:
    with pytest.raises(PtcValueError) as exc:
        validate_environment_arguments("a-echo", {"value": float("nan")})
    assert exc.value.path == "$.value"
    assert "non-finite" in str(exc.value)

    with pytest.raises(PtcValueError) as exc:
        validate_environment_arguments("a-echo", {"value": float("inf")})
    assert exc.value.path == "$.value"

    with pytest.raises(PtcValueError) as exc:
        validate_environment_arguments("a-echo", {"value": {1: "a"}})
    assert exc.value.path == "$.value"
    assert "keys must be strings" in str(exc.value)

    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    with pytest.raises(PtcValueError) as exc:
        validate_environment_arguments("a-echo", {"value": cyclic})
    assert exc.value.path == "$.value.self"
    assert "cycle" in str(exc.value)

    with pytest.raises(PtcValueError):
        validate_environment_arguments("a-echo", {"value": object()})

    clean = {"nested": [1, 2.5, True, None, "x"]}
    validate_environment_arguments("a-echo", clean)


def test_result_contract_and_codecell_size_limits() -> None:
    assert TARGET_MAX_FRAME_BYTES == MAX_FRAME_BYTES == 16 * 1024 * 1024
    assert CODECELL_MAX_TOOL_VALUE_BYTES == 1_048_576
    assert validate_environment_result("a-echo", {"ok": [1, 2]}) == {"ok": [1, 2]}
    with pytest.raises(PtcValueError) as exc:
        validate_environment_result("a-echo", {"bad": float("nan")})
    assert exc.value.path == "$.bad"
    with pytest.raises(PtcValueError) as exc:
        validate_environment_result("a-echo", {1, 2})
    assert "not rewritten" in str(exc.value)
    with pytest.raises(PtcValueError) as exc:
        validate_environment_result("a-echo", "x" * (CODECELL_MAX_TOOL_VALUE_BYTES + 1))
    assert exc.value.code == "ptc_result_too_large"
    assert "1048576" in str(exc.value)
    assert "16777216" in str(exc.value)

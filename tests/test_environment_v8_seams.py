"""V8 public environment seams: discovery worker, context bridging, lifecycle."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
import subprocess
import threading
import time
import venv
from typing import Any, cast

import pytest

from toolregistry import ErrorResult, ExecutionContext, ToolRegistry
from toolregistry.api import (
    EnvironmentToolBinding,
    EnvironmentWorker,
    ExecutionEngine,
    discover,
    environment_binding_for_tool,
    register_discovered_tools,
    remove_environment_group,
    retire_environment_generation,
    select_tools,
    unregister_environment_tools,
)
from toolregistry.environment import (
    DiscoveredTool,
    DiscoveryDiagnostic,
    EnvironmentHandshakeError,
    EnvironmentUnknownOutcome,
    build_discovery_payload,
    parse_discovery_payload,
)
from toolregistry.executor import (
    CancelledError,
    ExecutionHandle,
    HandleStatus,
    ProgressReport,
)
from toolregistry.executor._helpers import should_inject_context

_TOOLS_SOURCE = '''
import os
import time


def add(a: int, b: int = 0) -> int:
    """Add two integers."""
    return a + b


def emit(_ctx, value):
    _ctx.report_progress(0.5, "working", {"value": value})
    _ctx.report_result({"partial": value})
    return value + 1


def slow_coop(_ctx, marker=""):
    if marker:
        with open(marker, "a") as handle:
            handle.write("start\\n")
    for _ in range(2000):
        _ctx.check_cancelled()
        time.sleep(0.005)
    if marker:
        with open(marker, "a") as handle:
            handle.write("done\\n")
    return "coop-done"


def slow_block(seconds=10):
    time.sleep(seconds)
    return "slept"


def side_effect(marker, seconds=5):
    with open(marker, "a") as handle:
        handle.write("start\\n")
    time.sleep(seconds)
    with open(marker, "a") as handle:
        handle.write("done\\n")
    return "done"


def crash():
    os._exit(9)
'''


class _TargetEnv:
    def __init__(
        self,
        python: str,
        prefix: str,
        version: str,
        venv_dir: pathlib.Path,
    ) -> None:
        self.python = python
        self.prefix = prefix
        self.version = version
        self.venv_dir = venv_dir


@pytest.fixture(scope="module")
def target_env(tmp_path_factory: pytest.TempPathFactory) -> _TargetEnv:
    root = tmp_path_factory.mktemp("v8-env")
    venv_dir = root / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
    python = str(venv_dir / "bin" / "python")
    probe = subprocess.check_output(
        [
            python,
            "-I",
            "-c",
            (
                "import sys, sysconfig; "
                "print(sys.prefix); print(sys.version.split()[0]); "
                "print(sysconfig.get_paths()['purelib'])"
            ),
        ],
        text=True,
    ).splitlines()
    prefix, version, purelib = probe[0], probe[1], probe[2]
    package = pathlib.Path(purelib) / "v8_fixture_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "tools.py").write_text(_TOOLS_SOURCE, encoding="utf-8")
    return _TargetEnv(python, prefix, version, venv_dir)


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


def _wait_until(predicate: Any, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _discover_tools(
    env: _TargetEnv,
    names: tuple[str, ...],
    *,
    generation_id: str = "gen-disc",
) -> tuple[Any, tuple[DiscoveredTool, ...]]:
    with EnvironmentWorker(
        env.python,
        generation_id=generation_id,
        expected_prefix=env.prefix,
        expected_python_version=env.version,
        required_capabilities=("call", "discover"),
    ) as worker:
        result = discover(worker, "v8_fixture_pkg.tools", selection=list(names))
    return result, select_tools(result, selected=list(names))


def _register_env_tools(
    registry: ToolRegistry,
    engine: ExecutionEngine,
    env: _TargetEnv,
    names: tuple[str, ...],
    *,
    environment_id: str = "env-1",
    generation_id: str = "gen-1",
    namespace: str | None = None,
) -> tuple[Any, ...]:
    _result, tools = _discover_tools(env, names, generation_id=generation_id)
    return register_discovered_tools(
        registry,
        engine,
        tools,
        environment_id=environment_id,
        generation_id=generation_id,
        interpreter=env.python,
        module="v8_fixture_pkg.tools",
        qualname=None,
        selection=list(names),
        namespace=namespace,
        expected_prefix=env.prefix,
        expected_python_version=env.version,
        required_capabilities=("call", "discover"),
        allow_replace=True,
    )


def _manual_tool(
    name: str = "emit",
    *,
    parameters: dict[str, Any] | None = None,
    diagnostics: tuple[DiscoveryDiagnostic, ...] = (),
) -> DiscoveredTool:
    return DiscoveredTool(
        name=name,
        qualname=name,
        kind="function",
        resolution="attribute",
        description="fixture",
        is_async=False,
        parameters=parameters
        or {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        },
        output_schema=None,
        diagnostics=diagnostics,
    )


class _FakeHandle(ExecutionHandle):
    def __init__(self, value: Any = 7) -> None:
        self.value = value
        self.cancels = 0
        self.listeners: list[Any] = []
        self._released = threading.Event()
        self._released.set()
        self._cancelled = threading.Event()

    @property
    def execution_id(self) -> str:
        return "exec-fake"

    def cancel(self) -> bool:
        self.cancels += 1
        self._cancelled.set()
        self._released.set()
        return True

    def status(self) -> HandleStatus:
        return HandleStatus.COMPLETED

    def result(self, timeout: float | None = None) -> Any:
        self._released.wait(timeout)
        if self._cancelled.is_set():
            raise CancelledError("Execution was cancelled")
        for callback in list(self.listeners):
            callback(ProgressReport(0.5, "working", {"value": self.value}))
        return self.value

    async def result_async(self, timeout: float | None = None) -> Any:
        return self.result(timeout)

    def on_progress(self, callback: Any) -> Any:
        self.listeners.append(callback)

        def unsubscribe() -> None:
            if callback in self.listeners:
                self.listeners.remove(callback)

        return unsubscribe


# ---------------------------------------------------------------------------
# 1. Public worker / discovery client seam
# ---------------------------------------------------------------------------


def test_public_worker_context_manager_discovery_and_symlink_path(
    target_env: _TargetEnv, tmp_path: pathlib.Path
) -> None:
    with EnvironmentWorker(
        target_env.python,
        generation_id="gen-disc",
        expected_prefix=target_env.prefix,
        expected_python_version=target_env.version,
        required_capabilities=("call", "discover"),
    ) as worker:
        assert worker.started is True
        assert worker.alive is True
        assert worker.lost_detail == ""
        hello = worker.hello
        assert hello is not None
        assert hello["protocol"] == 1
        assert hello["generation"] == "gen-disc"
        assert "call" in hello["capabilities"]
        assert "discover" in hello["capabilities"]
        result = discover(worker, "v8_fixture_pkg.tools", selection=["add", "emit"])
        assert [tool.name for tool in result.tools] == ["add", "emit"]
        emit_tool = result.tool("emit")
        assert emit_tool is not None
        assert "_ctx" not in emit_tool.parameters.get("properties", {})
        assert "_ctx" not in emit_tool.parameters.get("required", [])
        raw = worker.discover(
            build_discovery_payload("v8_fixture_pkg.tools", selection=["add"])
        )
        parsed = parse_discovery_payload(raw)
        assert [tool.name for tool in parsed.tools] == ["add"]
    assert worker.alive is False
    worker.close()
    assert worker.alive is False

    link = tmp_path / "venv-link"
    link.symlink_to(target_env.venv_dir, target_is_directory=True)
    link_python = str(link / "bin" / "python")
    unstarted = EnvironmentWorker(link_python, generation_id="gen-link")
    assert unstarted.interpreter == link_python
    assert not os.path.realpath(unstarted.interpreter) == unstarted.interpreter
    unstarted.close(wait=False)
    with pytest.raises(ValueError):
        EnvironmentWorker("relative/python", generation_id="gen-link")


def test_worker_handshake_validation_and_loss_diagnostics(
    target_env: _TargetEnv,
) -> None:
    worker = EnvironmentWorker(
        target_env.python,
        generation_id="gen-bad-prefix",
        expected_prefix="/definitely/not/the/prefix",
    )
    with pytest.raises(EnvironmentHandshakeError, match="prefix mismatch"):
        worker.start()
    worker.close(wait=False)

    worker = EnvironmentWorker(
        target_env.python,
        generation_id="gen-bad-version",
        expected_python_version="99.99",
    )
    with pytest.raises(EnvironmentHandshakeError, match="python version mismatch"):
        worker.start()
    worker.close(wait=False)

    worker = EnvironmentWorker(
        target_env.python,
        generation_id="gen-bad-cap",
        required_capabilities=("call", "discover", "nope"),
    )
    with pytest.raises(
        EnvironmentHandshakeError, match="missing required capabilities"
    ):
        worker.start()
    worker.close(wait=False)

    with EnvironmentWorker(
        target_env.python,
        generation_id="gen-crash",
        expected_prefix=target_env.prefix,
        required_capabilities=("call", "discover"),
    ) as crash_worker:
        handle = crash_worker.call(
            "v8_fixture_pkg.tools", "crash", {}, execution_id="crash-1"
        )
        with pytest.raises(EnvironmentUnknownOutcome):
            handle.result(5)
        assert crash_worker.lost_detail
        assert "worker exited" in crash_worker.lost_detail
        assert "exit code" in crash_worker.diagnostics()
        assert crash_worker.alive is False


# ---------------------------------------------------------------------------
# 2. Direct ExecutionContext bridging
# ---------------------------------------------------------------------------


def test_registry_invoke_and_ainvoke_bridge_progress_for_environment_tools(
    target_env: _TargetEnv, engine_factory: Any
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    _register_env_tools(registry, engine, target_env, ("add", "emit"))
    emit_tool = registry.get_tool("emit")
    assert emit_tool is not None
    assert "_ctx" not in emit_tool.parameters.get("properties", {})
    assert "_ctx" not in emit_tool.parameters.get("required", [])
    assert "_ctx" not in cast(Any, emit_tool.callable).params
    assert should_inject_context(emit_tool.callable) is True
    assert getattr(emit_tool.callable, "_accepts_ctx", False) is True

    ctx = ExecutionContext()
    seen: list[ProgressReport] = []
    ctx._add_progress_listener(seen.append)
    result = registry.invoke("emit", {"value": 3}, context=ctx)
    assert result.result == "4"
    assert [(r.fraction, r.message, r.detail, r.kind) for r in seen] == [
        (0.5, "working", {"value": 3}, "progress"),
        (None, "", {"partial": 3}, "result"),
    ]

    async_ctx = ExecutionContext()
    async_seen: list[ProgressReport] = []
    async_ctx._add_progress_listener(async_seen.append)
    async_result = asyncio.run(
        registry.ainvoke("emit", {"value": 5}, context=async_ctx)
    )
    assert async_result.result == "6"
    assert [r.message for r in async_seen] == ["working", ""]
    assert async_seen[1].kind == "result"


def test_server_style_ctx_injection_on_tool_callable(
    target_env: _TargetEnv, engine_factory: Any
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    _register_env_tools(registry, engine, target_env, ("add", "emit"))
    tool = registry.get_tool("emit")
    assert tool is not None
    wrapper = cast(Any, tool.callable)

    ctx = ExecutionContext()
    seen: list[ProgressReport] = []
    ctx._add_progress_listener(seen.append)
    assert wrapper.call_sync(value=4, _ctx=ctx) == 5
    assert [r.message for r in seen] == ["working", ""]

    async_ctx = ExecutionContext()
    async_seen: list[ProgressReport] = []
    async_ctx._add_progress_listener(async_seen.append)
    assert asyncio.run(wrapper.call_async(value=6, _ctx=async_ctx)) == 7
    assert [r.message for r in async_seen] == ["working", ""]

    run_ctx = ExecutionContext()
    run_seen: list[ProgressReport] = []
    run_ctx._add_progress_listener(run_seen.append)
    assert tool.run({"value": 8}, ctx=run_ctx) == 9
    assert [r.message for r in run_seen] == ["working", ""]

    # A non-ExecutionContext _ctx is dropped, never sent to the worker.
    assert wrapper.call_sync(value=10, _ctx="not-a-context") == 11
    assert wrapper.call_sync(12, _ctx=ExecutionContext()) == 13
    # Caller-supplied _ctx in kwargs is stripped on the registry path too.
    assert (
        registry.invoke("emit", {"value": 14, "_ctx": ctx}, context=ctx).result == "15"
    )


def test_direct_environment_context_progress_cancel_cleanup_units(
    engine_factory: Any,
) -> None:
    engine = engine_factory()
    handles: list[_FakeHandle] = []
    submissions: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []

    def fake_submit(target: Any, arguments: dict[str, Any], **options: Any) -> Any:
        handle = _FakeHandle(value=arguments["value"] + 1)
        handles.append(handle)
        submissions.append((target, dict(arguments), dict(options)))
        return handle

    monkeypatch_engine = engine
    monkeypatch_engine._submit_environment = fake_submit  # type: ignore[method-assign]
    registry = ToolRegistry(engine=engine)
    registered = register_discovered_tools(
        registry,
        engine,
        [_manual_tool()],
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.mod",
        qualname=None,
    )
    tool = registered[0]
    wrapper = cast(Any, tool.callable)

    ctx = ExecutionContext()
    seen: list[ProgressReport] = []
    ctx._add_progress_listener(seen.append)
    assert wrapper.call_sync(value=2, _ctx=ctx) == 3
    assert submissions[-1][1] == {"value": 2}
    assert [r.message for r in seen] == ["working"]
    assert handles[-1].listeners == []
    ctx.cancel()
    assert handles[-1].cancels == 0

    # Pre-cancelled wrapper call raises and never submits.
    pre = ExecutionContext()
    pre.cancel()
    count = len(submissions)
    with pytest.raises(CancelledError):
        wrapper.call_sync(value=1, _ctx=pre)
    assert len(submissions) == count

    # Pre-cancelled registry invoke returns ErrorResult without dispatching.
    outcome = registry.invoke("emit", {"value": 1}, context=pre)
    assert isinstance(outcome, ErrorResult)
    assert "cancelled" in outcome.message.lower()
    assert len(submissions) == count

    # Caller cancellation reaches the in-flight handle and cleans up.
    blocked_handle = _FakeHandle(value=9)
    blocked_handle._released.clear()

    def blocking_submit(target: Any, arguments: dict[str, Any], **options: Any) -> Any:
        submissions.append((target, dict(arguments), dict(options)))
        return blocked_handle

    engine._submit_environment = blocking_submit  # type: ignore[method-assign]
    cancel_ctx = ExecutionContext()
    outcome_box: dict[str, Any] = {}

    def run_wrapper() -> None:
        try:
            outcome_box["value"] = wrapper.call_sync(value=3, _ctx=cancel_ctx)
        except BaseException as exc:
            outcome_box["error"] = exc

    expected_submissions = len(submissions) + 1
    thread = threading.Thread(target=run_wrapper)
    thread.start()
    assert _wait_until(
        lambda: "value" not in outcome_box and len(submissions) >= expected_submissions,
        5,
    )
    cancel_ctx.cancel()
    thread.join(5)
    assert not thread.is_alive()
    assert blocked_handle.cancels == 1
    assert isinstance(outcome_box.get("error"), CancelledError)
    cancel_ctx.cancel()
    assert blocked_handle.cancels == 1


def test_context_cancellation_cancels_cooperative_environment_call_no_replay(
    target_env: _TargetEnv,
    engine_factory: Any,
    tmp_path: pathlib.Path,
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    _register_env_tools(registry, engine, target_env, ("add", "slow_coop"))
    marker = tmp_path / "coop.marker"
    ctx = ExecutionContext()
    results: list[Any] = []

    def run() -> None:
        results.append(
            registry.invoke(
                "slow_coop",
                {"marker": str(marker)},
                context=ctx,
            )
        )

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert _wait_until(
            lambda: marker.exists() and "start" in marker.read_text(encoding="utf-8")
        )
        ctx.cancel()
        thread.join(8)
    finally:
        if thread.is_alive():
            thread.join(1)
    assert not thread.is_alive()
    assert results
    outcome = results[0]
    assert isinstance(outcome, ErrorResult)
    assert "cancelled" in outcome.message.lower()
    assert marker.read_text(encoding="utf-8").splitlines() == ["start"]
    # The worker remains usable (or is replaced) and no work was replayed.
    follow = registry.invoke("add", {"a": 2, "b": 4}, context=ExecutionContext())
    assert follow.result == "6"


def test_context_cancellation_direct_wrapper_and_deadline_timeout(
    target_env: _TargetEnv,
    engine_factory: Any,
    tmp_path: pathlib.Path,
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    _register_env_tools(
        registry, engine, target_env, ("slow_coop", "slow_block", "add")
    )
    marker = tmp_path / "wrapper.marker"
    tool = registry.get_tool("slow_coop")
    assert tool is not None
    wrapper = cast(Any, tool.callable)
    ctx = ExecutionContext()
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = wrapper.call_sync(marker=str(marker), _ctx=ctx)
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert _wait_until(
            lambda: marker.exists() and "start" in marker.read_text(encoding="utf-8")
        )
        ctx.cancel()
        thread.join(8)
    finally:
        if thread.is_alive():
            thread.join(1)
    assert not thread.is_alive()
    assert isinstance(box.get("error"), CancelledError)
    assert marker.read_text(encoding="utf-8").splitlines() == ["start"]

    slow = registry.get_tool("slow_block")
    assert slow is not None
    timed = dataclasses.replace(
        slow,
        metadata=dataclasses.replace(slow.metadata, timeout=0.2),
    )
    registry.register(timed, allow_replace=True)
    started = time.monotonic()
    timeout_outcome = registry.invoke("slow_block", {"seconds": 5})
    elapsed = time.monotonic() - started
    assert isinstance(timeout_outcome, ErrorResult)
    assert "timed out" in timeout_outcome.message.lower()
    assert elapsed < 3.0


# ---------------------------------------------------------------------------
# 3. Binding metadata, unregister and retire hooks
# ---------------------------------------------------------------------------


def test_environment_binding_metadata_and_lifecycle_hooks(
    target_env: _TargetEnv, engine_factory: Any
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    registered = _register_env_tools(
        registry, engine, target_env, ("add", "emit"), namespace="pkg"
    )
    add_tool = next(tool for tool in registered if tool.name == "pkg-add")
    binding = environment_binding_for_tool(add_tool)
    assert isinstance(binding, EnvironmentToolBinding)
    assert binding.environment_id == "env-1"
    assert binding.generation_id == "gen-1"
    assert binding.interpreter == target_env.python
    assert binding.source_id == add_tool.metadata.extra["source_id"]
    assert binding.module == "v8_fixture_pkg.tools"
    assert binding.qualname == "add"
    assert binding.tool_id == add_tool.metadata.extra["tool_id"]
    assert binding.schema == add_tool.parameters
    assert binding.output_schema == {"type": "integer"}
    assert binding.diagnostics == ()
    payload = binding.to_dict()
    assert json.loads(json.dumps(payload))["tool_id"] == binding.tool_id
    assert add_tool.metadata.extra["schema"] == add_tool.parameters

    def embedded(value: int) -> int:
        """Embedded tool."""
        return value

    registry.register(embedded)
    embedded_tool = registry.get_tool("embedded")
    assert embedded_tool is not None
    assert environment_binding_for_tool(embedded_tool) is None

    with pytest.raises(ValueError):
        unregister_environment_tools(registry)
    registry.disable("pkg-emit", reason="disabled for test")
    assert "pkg-emit" not in registry.list_tools()
    removed = unregister_environment_tools(
        registry, environment_id="env-1", generation_id="gen-1"
    )
    assert set(removed) == {"pkg-add", "pkg-emit"}
    assert registry.get_tool("pkg-add") is None
    assert registry.get_tool("pkg-emit") is None
    assert registry.get_tool("embedded") is embedded_tool
    assert (
        unregister_environment_tools(
            registry, environment_id="env-1", generation_id="gen-1"
        )
        == ()
    )

    assert remove_environment_group(engine, "env-1", "gen-1", wait=False) is True
    assert remove_environment_group(engine, "env-1", "gen-1", wait=False) is False

    # Idempotent combined retire after group removal.
    assert (
        retire_environment_generation(registry, engine, "env-1", "gen-1", wait=False)
        == ()
    )
    assert registry.get_tool("embedded") is embedded_tool


def test_registration_strips_ctx_schema_and_records_diagnostics(
    target_env: _TargetEnv, engine_factory: Any
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    diagnostic = DiscoveryDiagnostic(
        code="missing_annotation",
        message="value has no annotation",
        path=("parameters", "value"),
        severity="warning",
    )
    tool = _manual_tool(
        parameters={
            "type": "object",
            "properties": {
                "value": {"type": "integer"},
                "_ctx": {"type": "string"},
            },
            "required": ["value", "_ctx"],
        },
        diagnostics=(diagnostic,),
    )
    registered = register_discovered_tools(
        registry,
        engine,
        [tool],
        environment_id="env-strip",
        generation_id="gen-strip",
        interpreter=target_env.python,
        module="v8_fixture_pkg.tools",
        qualname=None,
    )[0]
    assert "_ctx" not in registered.parameters["properties"]
    assert registered.parameters.get("required") == ["value"]
    assert "_ctx" not in cast(Any, registered.callable).params
    binding = environment_binding_for_tool(registered)
    assert binding is not None
    assert binding.diagnostics == (
        {
            "code": "missing_annotation",
            "message": "value has no annotation",
            "path": ["parameters", "value"],
            "severity": "warning",
        },
    )
    assert binding.schema == registered.parameters
    retire_environment_generation(
        registry, engine, "env-strip", "gen-strip", wait=False
    )
    assert registry.get_tool(registered.name) is None


def test_retire_removes_disabled_environment_tools(
    target_env: _TargetEnv, engine_factory: Any
) -> None:
    engine = engine_factory()
    registry = ToolRegistry(engine=engine)
    registered = _register_env_tools(
        registry, engine, target_env, ("add",), namespace="pkg"
    )
    name = registered[0].name
    registry.disable(name, reason="disabled for retire test")
    assert name not in registry.list_tools()
    removed = retire_environment_generation(
        registry, engine, "env-1", "gen-1", wait=False
    )
    assert removed == (name,)
    assert registry.get_tool(name) is None
    assert remove_environment_group(engine, "env-1", "gen-1", wait=False) is False

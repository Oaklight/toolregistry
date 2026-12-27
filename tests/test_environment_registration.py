"""V2 registration, identity and execution-routing seam tests."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from toolregistry import ToolRegistry
from toolregistry.environment import (
    DiscoveredTool,
    DiscoveryDiagnostic,
    DiscoveryError,
    EnvironmentRegistrationError,
    compute_source_id,
    compute_tool_id,
    discover,
    register_discovered_tools,
    select_tools,
)
from toolregistry.environment import registration as registration_module
from toolregistry.tools.wrapper import BaseToolWrapper

REPO_ROOT = Path(__file__).resolve().parents[1]
DISCOVERY_MODULE = (
    REPO_ROOT / "src" / "toolregistry" / "executor" / "_environment_discovery.py"
)

_RUNNER = textwrap.dedent(
    """
    import importlib.util
    import json
    import sys

    discovery_path, target_root, payload_json = sys.argv[1:4]
    sys.path.insert(0, target_root)
    spec = importlib.util.spec_from_file_location(
        "_environment_discovery", discovery_path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.discover(json.loads(payload_json))
    print(json.dumps(result, allow_nan=False, sort_keys=True))
    """
)

_MODULE = textwrap.dedent(
    '''
    """Fixture tools for registration tests."""
    from __future__ import annotations

    from typing import Any, cast


    def add(a: int, b: int = 2) -> int:
        """Add two integers."""
        return a + b


    def optional_items(tags: list[str] | None = None) -> list[str] | None:
        """Return optional tags."""
        return tags


    async def async_echo(value: Any) -> Any:
        """Echo asynchronously."""
        return value


    def bad_positional(a: int, /) -> int:
        return a


    class Calculator:
        @staticmethod
        def multiply(a: int, b: int) -> int:
            return a * b
    '''
)


def _write_target(tmp_path: Path) -> Path:
    root = tmp_path / "target"
    package = root / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('"""Fixture package."""\n', encoding="utf-8")
    (package / "tools.py").write_text(_MODULE, encoding="utf-8")
    return root


def _run_target(root: Path, payload: dict) -> dict:
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _RUNNER,
            str(DISCOVERY_MODULE),
            str(root),
            json.dumps(payload),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


class _Client:
    def __init__(self, root: Path) -> None:
        self.root = root

    def discover(self, payload: dict) -> dict:
        return _run_target(self.root, payload)


@dataclass(frozen=True)
class _FakeTarget:
    environment_id: str
    generation_id: str
    interpreter: str
    source_id: str
    module: str
    qualname: str
    schema: dict[str, Any]
    tool_id: str


@dataclass
class _FakeHandle:
    value: Any
    error: BaseException | None = None

    def result(self, timeout: float | None = None) -> Any:
        if self.error is not None:
            raise self.error
        return self.value

    async def result_async(self, timeout: float | None = None) -> Any:
        if self.error is not None:
            raise self.error
        return self.value


class _FakeEngine:
    def __init__(self) -> None:
        self.groups: list[tuple[Any, dict[str, Any]]] = []
        self.submissions: list[Any] = []
        self.env_calls: list[tuple[Any, dict[str, Any]]] = []
        self.submit_calls: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []

    def _register_environment_group(self, target: Any, **kwargs: Any) -> None:
        self.groups.append((target, kwargs))

    def _environment_submission_for(self, target: Any):
        def submit(kwargs: dict[str, Any], **options: Any) -> _FakeHandle:
            self.submit_calls.append((target, dict(kwargs), dict(options)))
            return _FakeHandle(("submitted", target.tool_id, dict(kwargs)))

        self.submissions.append((target, submit))
        return submit

    def _submit_environment(
        self, target: Any, arguments: dict[str, Any], **kwargs: Any
    ) -> _FakeHandle:
        self.env_calls.append((target, dict(arguments)))
        return _FakeHandle(("direct", target.tool_id, dict(arguments)))


@pytest.fixture(autouse=True)
def fake_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        registration_module,
        "_create_target",
        lambda **fields: _FakeTarget(**fields),
    )


@pytest.fixture()
def discovered(tmp_path: Path):
    root = _write_target(tmp_path)
    client = _Client(root)
    result = discover(
        client, "pkg.tools", selection=["add", "optional_items", "async_echo"]
    )
    return root, result, select_tools(result)


def test_register_builds_snapshot_tools_and_engine_groups(discovered) -> None:
    _root, result, tools = discovered
    registry = ToolRegistry()
    engine = _FakeEngine()
    interpreter = "/opt/venvs/example/bin/python"
    registered = register_discovered_tools(
        registry,
        engine,
        tools,
        environment_id="env-1",
        generation_id="gen-1",
        interpreter=interpreter,
        module="pkg.tools",
        qualname=None,
        selection=["add", "optional_items", "async_echo"],
        namespace="pkg",
    )
    assert [tool.name for tool in registered] == [
        "pkg-add",
        "pkg-optional_items",
        "pkg-async_echo",
    ]
    assert set(registry.list_tools()) == {
        "pkg-add",
        "pkg-optional_items",
        "pkg-async_echo",
    }
    assert len(engine.groups) == 3
    expected_source = compute_source_id(
        environment_id="env-1",
        module="pkg.tools",
        qualname=None,
        selection=["async_echo", "add", "optional_items"],
    )
    for index, (target, kwargs) in enumerate(engine.groups):
        descriptor = tools[index]
        assert isinstance(target, _FakeTarget)
        assert target.environment_id == "env-1"
        assert target.generation_id == "gen-1"
        assert target.interpreter == interpreter
        assert target.source_id == expected_source
        assert target.module == "pkg.tools"
        assert target.qualname == descriptor.qualname
        assert target.tool_id == compute_tool_id(expected_source, descriptor.qualname)
        assert kwargs == {
            "max_workers": 1,
            "expected_prefix": None,
            "expected_python_version": None,
            "required_capabilities": ("call",),
        }
        assert target.schema["type"] == "object"
    add = registry.get_tool("pkg-add")
    assert add is not None
    assert isinstance(add.callable, BaseToolWrapper)
    add_wrapper = cast(Any, add.callable)
    assert add_wrapper.environment_target is engine.groups[0][0]
    assert add_wrapper.environment_engine is engine
    assert callable(add_wrapper.environment_submission)
    assert add.metadata.source == "environment"
    assert add.metadata.natural_backend == "inline"
    assert add.metadata.extra["environment_id"] == "env-1"
    assert add.metadata.extra["generation_id"] == "gen-1"
    assert add.metadata.extra["interpreter"] == interpreter
    assert add.metadata.extra["source_id"] == expected_source
    assert add.metadata.extra["module"] == "pkg.tools"
    assert add.metadata.extra["qualname"] == "add"
    assert add.metadata.extra["tool_id"] == engine.groups[0][0].tool_id
    assert add.metadata.extra["output_schema"] == {"type": "integer"}
    assert add.metadata.extra["diagnostics"] == []
    assert getattr(add, "_environment_target") is engine.groups[0][0]
    assert callable(getattr(add, "_environment_submission"))
    # Nullable parameter normalization drops the null branch for optional args.
    assert add.parameters == {
        "type": "object",
        "properties": {
            "a": {"type": "integer"},
            "b": {"type": "integer", "default": 2},
        },
        "required": ["a"],
    }
    optional_items = registry.get_tool("pkg-optional_items")
    assert optional_items is not None
    assert optional_items.parameters == {
        "type": "object",
        "properties": {
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "default": None,
            }
        },
    }


def test_registered_tools_route_through_environment_engine(discovered) -> None:
    _root, _result, tools = discovered
    registry = ToolRegistry()
    engine = _FakeEngine()
    registered = register_discovered_tools(
        registry,
        engine,
        tools,
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
    )
    add, _optional, async_echo = registered
    add_wrapper = cast(Any, add.callable)
    async_wrapper = cast(Any, async_echo.callable)
    assert add.run({"a": 5}) == (
        "direct",
        add_wrapper.environment_target.tool_id,
        {"a": 5},
    )
    assert engine.env_calls[-1][1] == {"a": 5}
    assert add_wrapper.call_sync(1, b=3) == (
        "direct",
        add_wrapper.environment_target.tool_id,
        {"a": 1, "b": 3},
    )
    assert async_echo.is_async is True
    result = asyncio.run(async_echo.arun({"value": {"k": 1}}))
    assert result == (
        "direct",
        async_wrapper.environment_target.tool_id,
        {"value": {"k": 1}},
    )


def test_registry_submission_hook_attaches_environment_callback(discovered) -> None:
    _root, _result, tools = discovered
    registry = ToolRegistry()
    if not hasattr(registry._engine, "_environment_submission_for"):
        pytest.skip("requires V1 environment engine integration")
    engine = _FakeEngine()
    registered = register_discovered_tools(
        registry,
        engine,
        tools[:1],
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
    )
    registry._engine = engine  # exercise the submission hook without workers
    fn = registry._submission_for(registered[0])
    submission = getattr(fn, "_environment_submission")
    wrapper = cast(Any, registered[0].callable)
    result = submission({"a": 3}, execution_id="exec-1", timeout=5.0)
    assert result.result() == (
        "submitted",
        wrapper.environment_target.tool_id,
        {"a": 3},
    )
    assert engine.submit_calls[-1][1] == {"a": 3}
    assert engine.submit_calls[-1][2] == {
        "execution_id": "exec-1",
        "timeout": 5.0,
    }


def test_interpreter_must_be_absolute_and_is_not_resolved(
    discovered, tmp_path: Path
) -> None:
    _root, _result, tools = discovered
    symlink = tmp_path / "venv-link"
    target_bin = tmp_path / "real-venv" / "bin"
    target_bin.mkdir(parents=True)
    (target_bin / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    symlink.symlink_to(tmp_path / "real-venv", target_is_directory=True)
    link_path = str(symlink / "bin" / "python")
    engine = _FakeEngine()
    register_discovered_tools(
        ToolRegistry(),
        engine,
        tools[:1],
        environment_id="env-1",
        generation_id="gen-1",
        interpreter=link_path,
        module="pkg.tools",
    )
    target = engine.groups[0][0]
    assert target.interpreter == link_path
    assert target.interpreter != str(tmp_path / "real-venv" / "bin" / "python")
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(
            ToolRegistry(),
            _FakeEngine(),
            tools[:1],
            environment_id="env-1",
            generation_id="gen-1",
            interpreter="relative/python",
            module="pkg.tools",
        )
    assert exc.value.code == "invalid_environment_binding"
    assert exc.value.path == ("interpreter",)


def test_registration_validates_binding_engine_and_tools(discovered) -> None:
    _root, _result, tools = discovered
    base: dict[str, Any] = dict(
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
    )
    for field in ("environment_id", "generation_id", "interpreter"):
        kwargs: dict[str, Any] = {**base, field: ""}
        with pytest.raises(EnvironmentRegistrationError) as exc:
            register_discovered_tools(
                ToolRegistry(), _FakeEngine(), tools[:1], **kwargs
            )
        assert exc.value.code == "invalid_environment_binding"
        assert exc.value.path == (field,)
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(ToolRegistry(), object(), tools[:1], **base)
    assert exc.value.code == "invalid_environment_engine"
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(ToolRegistry(), _FakeEngine(), [], **base)
    assert exc.value.code == "empty_selection"
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(
            ToolRegistry(),
            _FakeEngine(),
            tools[:1],
            **base,
            namespace=cast(Any, True),
        )
    assert exc.value.code == "invalid_environment_binding"
    assert exc.value.path == ("namespace",)

    duplicate = [
        DiscoveredTool(
            name="Add",
            qualname="Add",
            kind="function",
            resolution="attribute",
            description="",
            is_async=False,
            parameters={"type": "object", "properties": {}},
            output_schema=None,
        ),
        DiscoveredTool(
            name="add",
            qualname="add",
            kind="function",
            resolution="attribute",
            description="",
            is_async=False,
            parameters={"type": "object", "properties": {}},
            output_schema=None,
        ),
    ]
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(ToolRegistry(), _FakeEngine(), duplicate, **base)
    assert exc.value.code == "duplicate_tool_name"
    assert exc.value.path == ("tools", "1", "name")

    unsupported = DiscoveredTool(
        name="bad",
        qualname="bad",
        kind="function",
        resolution="attribute",
        description="",
        is_async=False,
        parameters={"type": "object", "properties": {}},
        output_schema=None,
        diagnostics=(
            DiscoveryDiagnostic(
                code="unsupported_parameter_kind",
                message="bad",
                path=("parameters", "x"),
            ),
        ),
    )
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(ToolRegistry(), _FakeEngine(), [unsupported], **base)
    assert exc.value.code == "unsupported_callable"
    assert exc.value.path == ("tools", "0", "diagnostics")


def test_registration_uses_tool_qualname_and_selection_identity(discovered) -> None:
    _root, _result, tools = discovered
    engine = _FakeEngine()
    register_discovered_tools(
        ToolRegistry(),
        engine,
        tools,
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
        selection=["async_echo", "add", "optional_items"],
    )
    explicit_source = compute_source_id(
        environment_id="env-1",
        module="pkg.tools",
        selection=["optional_items", "add", "async_echo", "add"],
    )
    assert {target.source_id for target, _ in engine.groups} == {explicit_source}
    explicit_engine = _FakeEngine()
    register_discovered_tools(
        ToolRegistry(),
        explicit_engine,
        tools,
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
        source_id=explicit_source,
    )
    assert {t.source_id for t, _ in explicit_engine.groups} == {explicit_source}
    with pytest.raises(EnvironmentRegistrationError) as exc:
        register_discovered_tools(
            ToolRegistry(),
            _FakeEngine(),
            tools[:1],
            environment_id="env-1",
            generation_id="gen-1",
            interpreter="/opt/venv/bin/python",
            module="pkg.tools",
            source_id="",
        )
    assert exc.value.code == "invalid_environment_binding"
    assert exc.value.path == ("source_id",)


def test_registration_replace_warning_semantics(discovered) -> None:
    _root, _result, tools = discovered
    registry = ToolRegistry()
    kwargs: dict[str, Any] = dict(
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
    )
    register_discovered_tools(registry, _FakeEngine(), tools[:1], **kwargs)
    with pytest.warns(UserWarning, match="already registered"):
        register_discovered_tools(registry, _FakeEngine(), tools[:1], **kwargs)
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        register_discovered_tools(
            registry, _FakeEngine(), tools[:1], allow_replace=True, **kwargs
        )


def test_identity_helpers_are_stable_and_discriminating() -> None:
    base = compute_source_id(
        environment_id="env-1",
        module="pkg.tools",
        qualname="Tools",
        selection=["run", "stop"],
    )
    assert base.startswith("src_")
    assert len(base) == 4 + 64
    same = compute_source_id(
        environment_id="env-1",
        module="pkg.tools",
        qualname="Tools",
        selection=["stop", "run", "run"],
    )
    assert same == base
    changed_env = compute_source_id(
        environment_id="env-2",
        module="pkg.tools",
        qualname="Tools",
        selection=["run", "stop"],
    )
    changed_selection = compute_source_id(
        environment_id="env-1",
        module="pkg.tools",
        qualname="Tools",
        selection=["run"],
    )
    changed_module = compute_source_id(
        environment_id="env-1",
        module="pkg.other",
        qualname="Tools",
        selection=["run", "stop"],
    )
    assert len({base, changed_env, changed_selection, changed_module}) == 4
    unbound = compute_source_id(module="pkg.tools")
    assert unbound != compute_source_id(environment_id="env-1", module="pkg.tools")
    tool_a = compute_tool_id(base, "Tools.run")
    tool_b = compute_tool_id(base, "Tools.stop")
    assert tool_a.startswith("tool_")
    assert len(tool_a) == 5 + 64
    assert tool_a != tool_b
    assert tool_a != compute_tool_id(changed_env, "Tools.run")
    assert tool_a == compute_tool_id(base, "Tools.run")
    with pytest.raises(ValueError):
        compute_source_id(module="")
    with pytest.raises(ValueError):
        compute_source_id(module="m", selection=[""])
    with pytest.raises(ValueError):
        compute_tool_id("", "run")
    with pytest.raises(ValueError):
        compute_tool_id("src_x", "")


def test_discovery_selection_and_registration_flow(tmp_path: Path) -> None:
    root = _write_target(tmp_path)
    client = _Client(root)
    preview = discover(client, "pkg.tools")
    names = [tool.name for tool in preview.tools]
    assert names == ["add", "async_echo", "bad_positional", "optional_items"]
    bad = preview.tool("bad_positional")
    assert bad is not None and not bad.supported
    with pytest.raises(DiscoveryError) as exc:
        select_tools(preview)
    assert exc.value.code == "unsupported_callable"
    selected = select_tools(preview, ["add", "async_echo"])
    engine = _FakeEngine()
    registry = ToolRegistry()
    registered = register_discovered_tools(
        registry,
        engine,
        selected,
        environment_id="env-9",
        generation_id="gen-9",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
        qualname=None,
        selection=["add", "async_echo"],
    )
    assert [tool.name for tool in registered] == ["add", "async_echo"]
    assert registry.get_tool("add") is registered[0]
    assert engine.groups[0][0].qualname == "add"
    assert engine.groups[1][0].qualname == "async_echo"
    assert engine.groups[1][0].schema == {
        "type": "object",
        "properties": {"value": {}},
        "required": ["value"],
    }


def test_class_method_registration_flow(tmp_path: Path) -> None:
    root = _write_target(tmp_path)
    client = _Client(root)
    result = discover(client, "pkg.tools", qualname="Calculator")
    selected = select_tools(result, ["multiply"])
    engine = _FakeEngine()
    registry = ToolRegistry()
    registered = register_discovered_tools(
        registry,
        engine,
        selected,
        environment_id="env-1",
        generation_id="gen-1",
        interpreter="/opt/venv/bin/python",
        module="pkg.tools",
        qualname="Calculator",
        selection=["multiply"],
    )
    assert [tool.name for tool in registered] == ["multiply"]
    target = engine.groups[0][0]
    assert target.qualname == "Calculator.multiply"
    assert target.source_id == compute_source_id(
        environment_id="env-1",
        module="pkg.tools",
        qualname="Calculator",
        selection=["multiply"],
    )

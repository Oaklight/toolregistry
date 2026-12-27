"""V2 target discovery payload, diagnostics and selection tests.

The discovery payload is produced by ``executor._environment_discovery``
loaded in an isolated interpreter subprocess (``python -I``) so the host test
process never imports target modules.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from toolregistry.environment import (
    DiscoveredTool,
    DiscoveryDiagnostic,
    DiscoveryError,
    DiscoveryResult,
    DistributionInfo,
    build_discovery_payload,
    discover,
    parse_discovery_payload,
    select_tools,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DISCOVERY_MODULE = (
    REPO_ROOT / "src" / "toolregistry" / "executor" / "_environment_discovery.py"
)

_TARGET_RUNNER = textwrap.dedent(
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
    payload = json.loads(payload_json)
    result = module.discover(payload)
    print(json.dumps(result, allow_nan=False, sort_keys=True))
    """
)

_TOOLS_MODULE = textwrap.dedent(
    '''
    """Fixture target module."""
    from __future__ import annotations

    import asyncio
    from dataclasses import dataclass
    from enum import Enum
    from typing import Annotated, Any, Literal, NewType, TypedDict

    from .other import imported_func

    UserID = NewType("UserID", int)


    @dataclass
    class Record:
        value: int


    class Color(Enum):
        RED = "red"
        BLUE = "blue"


    class Payload(TypedDict):
        name: str
        count: int


    class PartialPayload(TypedDict, total=False):
        label: str


    class Bounds:
        def __init__(self) -> None:
            self.ge = 0
            self.le = 10
            self.description = "bounded integer"


    class BadDefault:
        pass


    _BAD_DEFAULT = BadDefault()
    _CYCLE: list[Any] = []
    _CYCLE.append(_CYCLE)


    def _hidden(x: int) -> int:
        """Private helper."""
        return x


    def add(a: int, b: int = 2) -> int:
        """Add two integers."""
        raise RuntimeError("discovery must not call this")


    def optional_list(
        tags: list[str] | None = None, *, mode: Literal["fast", "slow"] = "fast"
    ) -> str:
        """Optional list and literal."""
        raise AssertionError("not called")


    def required_nullable(value: int | None) -> int | None:
        raise AssertionError("not called")


    def constrained(
        x: Annotated[int, Bounds()], label: Annotated[str, "ignored"] = "x"
    ) -> str:
        raise AssertionError("not called")


    def structured(
        user: Payload, partial: PartialPayload, uid: UserID
    ) -> Payload:
        raise AssertionError("not called")


    def mappings_and_sequences(
        data: dict[str, int], items: list[Payload], spread: dict[str, Any]
    ) -> list[int]:
        raise AssertionError("not called")


    async def async_echo(value: Any) -> Any:
        raise AssertionError("not called")


    def with_context(value: int, _ctx) -> int:
        """Uses the worker-injected context explicitly."""
        raise AssertionError("not called")


    def bad_kinds(a: int, /, *args: int, **kwargs: str) -> None:
        raise AssertionError("not called")


    def bad_annotations(
        record: Record,
        color: Color,
        unknown: MissingName,
        nested: list[Record],
        keyed: dict[int, str],
        enum_list: list[Color],
        frozen: set[int],
    ) -> None:
        raise AssertionError("not called")


    def bad_defaults(
        nan: float = float("nan"),
        tup: list[int] = (1, 2),
        obj: Any = _BAD_DEFAULT,
        cycle: Any = _CYCLE,
    ) -> None:
        raise AssertionError("not called")


    def untyped(x, y: int = 1) -> None:
        """One parameter without an annotation."""


    def bad_return(x: int) -> Record:
        """Unsupported return annotation is only a warning."""


    def unresolved_return(x: int) -> NoSuchReturn:
        """Unresolved return annotation is only a warning."""


    class Calculator:
        """Stateless calculator."""

        def __init__(self) -> None:
            pass

        @staticmethod
        def static_add(a: int, b: int) -> int:
            """Static add."""
            raise AssertionError("not called")

        @classmethod
        def describe(cls, prefix: str) -> str:
            """Class method."""
            raise AssertionError("not called")

        def increment(self, value: int = 1) -> int:
            """Increment value."""
            raise AssertionError("not called")

        def _private(self) -> None:
            pass


    class NeedsInit:
        def __init__(self, seed: int) -> None:
            self.seed = seed

        def bump(self, value: int) -> int:
            raise AssertionError("not called")

        @staticmethod
        def static_ok(x: int) -> int:
            return x


    class ExplodingInit:
        def __init__(self) -> None:
            raise RuntimeError("discovery must not instantiate classes")

        def method(self, value: int) -> int:
            raise AssertionError("not called")


    class Caller:
        def __call__(self, value: int, scale: int = 1) -> int:
            """Callable instance."""
            raise AssertionError("not called")


    caller = Caller()
    '''
)


def _write_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "target"
    package = root / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('"""Fixture package."""\n', encoding="utf-8")
    (package / "other.py").write_text(
        "from __future__ import annotations\n\n"
        "def imported_func(x: int) -> int:\n"
        "    return x\n",
        encoding="utf-8",
    )
    (package / "tools.py").write_text(_TOOLS_MODULE, encoding="utf-8")
    (package / "empty.py").write_text(
        '"""No functions here."""\nVALUE = 1\n', encoding="utf-8"
    )
    (package / "poison.py").write_text(
        'raise RuntimeError("target module must only be imported in target")\n',
        encoding="utf-8",
    )
    dist_info = root / "pkg-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: pkg\nVersion: 1.0\n", encoding="utf-8"
    )
    (dist_info / "top_level.txt").write_text("pkg\n", encoding="utf-8")
    return root


def _run_target(root: Path, payload: Any) -> dict:
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _TARGET_RUNNER,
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


@pytest.fixture()
def target_root(tmp_path: Path) -> Path:
    return _write_fixture(tmp_path)


@pytest.fixture()
def tools_payload(target_root: Path) -> dict:
    result = _run_target(target_root, {"module": "pkg.tools"})
    assert "pkg.tools" not in sys.modules
    return result


class _SubprocessClient:
    """Minimal worker-shaped client invoking the target discovery script."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.requests: list[dict] = []

    def discover(self, payload: dict) -> dict:
        self.requests.append(payload)
        return _run_target(self.root, payload)


def test_target_discovery_payload_shape_and_inventory(tools_payload: dict) -> None:
    assert tools_payload["schema_version"] == 1
    assert tools_payload["module"] == "pkg.tools"
    assert tools_payload["module_file"].endswith("pkg/tools.py")
    assert tools_payload["qualname"] is None
    assert tools_payload["distributions"] == [{"name": "pkg", "version": "1.0"}]
    assert tools_payload["diagnostics"] == []
    names = [tool["name"] for tool in tools_payload["tools"]]
    assert names == sorted(names)
    assert "_hidden" not in names
    assert "imported_func" not in names
    assert "caller" not in names


def test_discovered_schema_defaults_and_required(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    add = result.tool("add")
    assert add is not None
    assert add.description == "Add two integers."
    assert add.kind == "function"
    assert add.resolution == "attribute"
    assert add.is_async is False
    assert add.parameters == {
        "type": "object",
        "properties": {
            "a": {"type": "integer"},
            "b": {"type": "integer", "default": 2},
        },
        "required": ["a"],
    }
    assert add.output_schema == {"type": "integer"}
    assert add.supported


def test_optional_nullable_and_literal_schemas(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    optional = result.tool("optional_list")
    assert optional is not None
    props = optional.parameters["properties"]
    assert props["tags"]["anyOf"] == [
        {"type": "array", "items": {"type": "string"}},
        {"type": "null"},
    ]
    assert props["tags"]["default"] is None
    assert props["mode"] == {
        "enum": ["fast", "slow"],
        "type": "string",
        "default": "fast",
    }
    assert optional.parameters.get("required", []) == []
    required_nullable = result.tool("required_nullable")
    assert required_nullable is not None
    assert required_nullable.parameters["required"] == ["value"]
    assert required_nullable.parameters["properties"]["value"] == {
        "anyOf": [{"type": "integer"}, {"type": "null"}]
    }


def test_annotated_constraints_and_typed_dicts(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    constrained = result.tool("constrained")
    assert constrained is not None
    x = constrained.parameters["properties"]["x"]
    assert x == {
        "type": "integer",
        "minimum": 0,
        "maximum": 10,
        "description": "bounded integer",
    }
    structured = result.tool("structured")
    assert structured is not None
    props = structured.parameters["properties"]
    assert props["user"] == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "count": {"type": "integer"},
        },
        "required": ["name", "count"],
    }
    assert props["partial"] == {
        "type": "object",
        "properties": {"label": {"type": "string"}},
    }
    assert props["uid"] == {"type": "integer"}
    assert structured.output_schema == props["user"]


def test_async_and_mapping_sequence_schemas(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    async_echo = result.tool("async_echo")
    assert async_echo is not None
    assert async_echo.is_async is True
    assert async_echo.parameters["properties"] == {"value": {}}
    mapped = result.tool("mappings_and_sequences")
    assert mapped is not None
    props = mapped.parameters["properties"]
    assert props["data"] == {
        "type": "object",
        "additionalProperties": {"type": "integer"},
    }
    assert props["items"] == {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "count": {"type": "integer"},
            },
            "required": ["name", "count"],
        },
    }
    assert props["spread"] == {"type": "object", "additionalProperties": {}}


def test_context_parameter_is_excluded_from_schema(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    tool = result.tool("with_context")
    assert tool is not None
    assert tool.supported
    assert tool.diagnostics == ()
    assert tool.parameters == {
        "type": "object",
        "properties": {"value": {"type": "integer"}},
        "required": ["value"],
    }
    assert tool.output_schema == {"type": "integer"}


def test_unsupported_argument_kinds_reported(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    bad = result.tool("bad_kinds")
    assert bad is not None
    assert not bad.supported
    diagnostics = [(d.code, d.path, d.severity) for d in bad.diagnostics]
    assert ("unsupported_parameter_kind", ("parameters", "a"), "error") in diagnostics
    assert (
        "unsupported_parameter_kind",
        ("parameters", "args"),
        "error",
    ) in diagnostics
    assert (
        "unsupported_parameter_kind",
        ("parameters", "kwargs"),
        "error",
    ) in diagnostics
    assert "a" in bad.parameters["properties"]
    assert "args" not in bad.parameters["properties"]
    assert "kwargs" not in bad.parameters["properties"]


def test_unsupported_annotations_reported_with_paths(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    bad = result.tool("bad_annotations")
    assert bad is not None
    assert not bad.supported
    detail = {(d.code, d.path) for d in bad.diagnostics}
    assert ("unsupported_annotation", ("parameters", "record")) in detail
    assert ("unsupported_annotation", ("parameters", "color")) in detail
    assert ("unresolved_annotation", ("parameters", "unknown")) in detail
    assert ("unsupported_annotation", ("parameters", "nested", "items")) in detail
    assert (
        "unsupported_annotation",
        ("parameters", "keyed", "additionalProperties"),
    ) in detail
    assert ("unsupported_annotation", ("parameters", "enum_list", "items")) in detail
    assert ("unsupported_annotation", ("parameters", "frozen")) in detail
    messages = {d.path[1]: d.message for d in bad.diagnostics}
    assert "Enum" in messages["color"]
    assert "dataclass" in messages["record"]
    assert "no coercion" in messages["keyed"]
    assert "no implicit adapter" in messages["frozen"]
    # Unsupported parameters still keep a schema-shaped property mapping.
    assert set(bad.parameters["properties"]) == {
        "record",
        "color",
        "unknown",
        "nested",
        "keyed",
        "enum_list",
        "frozen",
    }


def test_unsupported_defaults_reported(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    bad = result.tool("bad_defaults")
    assert bad is not None
    assert not bad.supported
    paths = {d.path for d in bad.diagnostics if d.code == "unsupported_default"}
    assert paths == {
        ("parameters", "nan"),
        ("parameters", "tup"),
        ("parameters", "obj"),
        ("parameters", "cycle"),
    }
    warnings = [d for d in bad.diagnostics if d.code == "missing_annotation"]
    assert warnings == []
    assert "default" not in bad.parameters["properties"]["nan"]


def test_missing_annotation_is_warning_and_allows_registration(
    tools_payload: dict,
) -> None:
    result = parse_discovery_payload(tools_payload)
    untyped = result.tool("untyped")
    assert untyped is not None
    assert untyped.supported
    assert [d.code for d in untyped.warnings] == ["missing_annotation"]
    assert untyped.diagnostics[0].severity == "warning"
    assert untyped.parameters["properties"]["x"] == {}
    assert untyped.parameters["properties"]["y"] == {
        "type": "integer",
        "default": 1,
    }
    selected = select_tools(result, ["untyped"])
    assert [tool.name for tool in selected] == ["untyped"]


def test_return_annotation_warnings_do_not_block(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    bad_return = result.tool("bad_return")
    assert bad_return is not None
    assert bad_return.supported
    assert bad_return.output_schema is None
    assert [d.code for d in bad_return.warnings] == ["unsupported_return_annotation"]
    assert bad_return.warnings[0].path == ("return",)
    unresolved = result.tool("unresolved_return")
    assert unresolved is not None
    assert unresolved.supported
    assert unresolved.warnings[0].code == "unsupported_return_annotation"


def test_explicit_class_qualname_discovers_methods(target_root: Path) -> None:
    payload = _run_target(
        target_root, {"module": "pkg.tools", "qualname": "Calculator"}
    )
    result = parse_discovery_payload(payload)
    names = [tool.name for tool in result.tools]
    assert names == ["describe", "increment", "static_add"]
    describe = result.tool("describe")
    assert describe is not None
    assert describe.qualname == "Calculator.describe"
    assert describe.kind == "classmethod"
    assert describe.parameters == {
        "type": "object",
        "properties": {"prefix": {"type": "string"}},
        "required": ["prefix"],
    }
    increment = result.tool("increment")
    assert increment is not None
    assert increment.kind == "method"
    assert increment.resolution == "instance_method"
    assert increment.parameters == {
        "type": "object",
        "properties": {"value": {"type": "integer", "default": 1}},
    }
    assert increment.supported
    static_add = result.tool("static_add")
    assert static_add is not None
    assert static_add.kind == "staticmethod"
    assert static_add.resolution == "attribute"
    assert static_add.description == "Static add."


def test_class_requiring_constructor_arguments_marks_instance_methods(
    target_root: Path,
) -> None:
    payload = _run_target(target_root, {"module": "pkg.tools", "qualname": "NeedsInit"})
    result = parse_discovery_payload(payload)
    bump = result.tool("bump")
    assert bump is not None
    assert not bump.supported
    assert bump.resolution == "instance_method"
    assert [d.code for d in bump.errors] == ["unsupported_callable"]
    assert bump.errors[0].path == ("callable",)
    assert "seed" in bump.errors[0].message
    static_ok = result.tool("static_ok")
    assert static_ok is not None
    assert static_ok.supported


def test_discovery_never_instantiates_zero_arg_class(target_root: Path) -> None:
    payload = _run_target(
        target_root, {"module": "pkg.tools", "qualname": "ExplodingInit"}
    )
    result = parse_discovery_payload(payload)
    method = result.tool("method")
    assert method is not None
    assert method.supported
    assert method.parameters == {
        "type": "object",
        "properties": {"value": {"type": "integer"}},
        "required": ["value"],
    }


def test_explicit_instance_method_qualname_uses_instance_resolution(
    target_root: Path,
) -> None:
    payload = _run_target(
        target_root,
        {"module": "pkg.tools", "qualname": "Calculator.increment"},
    )
    result = parse_discovery_payload(payload)
    assert [tool.name for tool in result.tools] == ["increment"]
    increment = result.tools[0]
    assert increment.kind == "method"
    assert increment.resolution == "instance_method"
    assert increment.qualname == "Calculator.increment"
    assert increment.parameters == {
        "type": "object",
        "properties": {"value": {"type": "integer", "default": 1}},
    }


def test_explicit_static_and_class_method_qualnames_use_attribute_resolution(
    target_root: Path,
) -> None:
    static = parse_discovery_payload(
        _run_target(
            target_root,
            {"module": "pkg.tools", "qualname": "Calculator.static_add"},
        )
    )
    assert static.tools[0].resolution == "attribute"
    assert static.tools[0].parameters["required"] == ["a", "b"]
    describe = parse_discovery_payload(
        _run_target(
            target_root,
            {"module": "pkg.tools", "qualname": "Calculator.describe"},
        )
    )
    assert describe.tools[0].resolution == "attribute"
    assert describe.tools[0].parameters == {
        "type": "object",
        "properties": {"prefix": {"type": "string"}},
        "required": ["prefix"],
    }


def test_explicit_function_qualname_and_callable_instance(target_root: Path) -> None:
    single = _run_target(target_root, {"module": "pkg.tools", "qualname": "add"})
    result = parse_discovery_payload(single)
    assert [tool.name for tool in result.tools] == ["add"]
    caller_payload = _run_target(
        target_root, {"module": "pkg.tools", "qualname": "caller"}
    )
    caller = parse_discovery_payload(caller_payload).tool("caller")
    assert caller is not None
    assert caller.kind == "callable"
    assert caller.resolution == "attribute"
    assert caller.parameters == {
        "type": "object",
        "properties": {
            "value": {"type": "integer"},
            "scale": {"type": "integer", "default": 1},
        },
        "required": ["value"],
    }


def test_selection_filters_in_target(target_root: Path) -> None:
    client = _SubprocessClient(target_root)
    result = discover(client, "pkg.tools", selection=["optional_list", "add"])
    assert [tool.name for tool in result.tools] == ["optional_list", "add"]
    assert client.requests == [
        {"module": "pkg.tools", "selection": ["optional_list", "add"]}
    ]
    assert select_tools(result) == result.tools


def test_unknown_selection_reported_by_target(target_root: Path) -> None:
    payload = _run_target(
        target_root, {"module": "pkg.tools", "selection": ["add", "missing"]}
    )
    result = parse_discovery_payload(payload)
    assert [tool.name for tool in result.tools] == ["add"]
    assert result.errors[0].code == "unknown_selection"
    assert result.errors[0].path == ("selection", "missing")
    with pytest.raises(DiscoveryError) as excinfo:
        select_tools(result)
    assert excinfo.value.code == "unknown_selection"


def test_module_level_diagnostics(target_root: Path) -> None:
    imported = parse_discovery_payload(
        _run_target(target_root, {"module": "pkg.missing"})
    )
    assert imported.errors[0].code == "import_error"
    assert imported.errors[0].path == ("module",)
    with pytest.raises(DiscoveryError) as excinfo:
        select_tools(imported)
    assert excinfo.value.code == "import_error"

    poison = parse_discovery_payload(_run_target(target_root, {"module": "pkg.poison"}))
    assert poison.errors[0].code == "import_error"
    assert "RuntimeError" in poison.errors[0].message

    bad_qualname = parse_discovery_payload(
        _run_target(target_root, {"module": "pkg.tools", "qualname": "Missing.attr"})
    )
    assert bad_qualname.errors[0].code == "unknown_qualname"
    assert bad_qualname.errors[0].path == ("qualname",)

    empty = parse_discovery_payload(_run_target(target_root, {"module": "pkg.empty"}))
    assert empty.errors[0].code == "no_public_callables"
    with pytest.raises(DiscoveryError) as empty_exc:
        select_tools(empty)
    assert empty_exc.value.code == "no_public_callables"


def test_invalid_target_payloads_reported(target_root: Path) -> None:
    not_object = _run_target(target_root, ["not", "object"])
    assert not_object["diagnostics"][0]["code"] == "invalid_payload"
    missing_module = _run_target(target_root, {"module": ""})
    assert missing_module["diagnostics"][0]["code"] == "invalid_payload"
    assert missing_module["diagnostics"][0]["path"] == ["module"]
    bad_selection = _run_target(
        target_root, {"module": "pkg.tools", "selection": "add"}
    )
    assert bad_selection["diagnostics"][0]["code"] == "invalid_payload"
    assert bad_selection["diagnostics"][0]["path"] == ["selection"]


def test_host_never_imports_target_and_poison_is_harmless(
    target_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_name = "pkg.poison_target_sentinel"
    import builtins

    real_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == module_name or name.startswith("pkg."):
            raise AssertionError(f"host attempted to import {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    fake_payload = {
        "schema_version": 1,
        "module": module_name,
        "module_file": "/nonexistent/pkg/poison.py",
        "qualname": "call",
        "distributions": [{"name": "pkg", "version": "1.0"}],
        "tools": [
            {
                "name": "call",
                "qualname": "call",
                "kind": "function",
                "resolution": "attribute",
                "description": "Never imported on the host.",
                "is_async": False,
                "parameters": {
                    "type": "object",
                    "properties": {"x": {"type": "integer"}},
                    "required": ["x"],
                },
                "output_schema": None,
                "diagnostics": [],
            }
        ],
        "diagnostics": [],
    }
    result = parse_discovery_payload(fake_payload)
    selected = select_tools(result, ["call"])
    assert selected[0].name == "call"
    assert selected[0].description == "Never imported on the host."
    assert module_name not in sys.modules
    assert "pkg.tools" not in sys.modules


def test_select_tools_errors() -> None:
    payload = {
        "schema_version": 1,
        "module": "pkg.example",
        "module_file": None,
        "qualname": None,
        "distributions": [],
        "tools": [
            {
                "name": "ok",
                "qualname": "ok",
                "kind": "function",
                "resolution": "attribute",
                "description": "",
                "is_async": False,
                "parameters": {"type": "object", "properties": {}},
                "output_schema": None,
                "diagnostics": [],
            },
            {
                "name": "bad",
                "qualname": "bad",
                "kind": "function",
                "resolution": "attribute",
                "description": "",
                "is_async": False,
                "parameters": {"type": "object", "properties": {}},
                "output_schema": None,
                "diagnostics": [
                    {
                        "code": "unsupported_parameter_kind",
                        "message": "bad",
                        "path": ["parameters", "x"],
                        "severity": "error",
                    }
                ],
            },
        ],
        "diagnostics": [],
    }
    result = parse_discovery_payload(payload)
    assert [t.name for t in select_tools(result, ["ok"])] == ["ok"]
    with pytest.raises(DiscoveryError) as excinfo:
        select_tools(result)
    assert excinfo.value.code == "unsupported_callable"
    assert excinfo.value.path == ("selection", "bad")
    assert excinfo.value.diagnostics[0].code == "unsupported_parameter_kind"
    with pytest.raises(DiscoveryError) as unknown:
        select_tools(result, ["nope"])
    assert unknown.value.code == "unknown_selection"
    assert unknown.value.path == ("selection", "nope")
    with pytest.raises(DiscoveryError) as dup:
        select_tools(result, ["ok", "ok"])
    assert dup.value.code == "duplicate_selection"
    with pytest.raises(DiscoveryError) as empty:
        select_tools(result, [])
    assert empty.value.code == "empty_selection"


def test_payload_validation_rejects_malformed() -> None:
    good = {
        "schema_version": 1,
        "module": "m",
        "module_file": None,
        "qualname": None,
        "distributions": [],
        "tools": [],
        "diagnostics": [],
    }
    assert parse_discovery_payload(good).module == "m"
    bad_version = {**good, "schema_version": 2}
    with pytest.raises(DiscoveryError) as exc:
        parse_discovery_payload(bad_version)
    assert exc.value.code == "invalid_discovery_payload"
    assert exc.value.path == ("schema_version",)
    extra_key = {**good, "extra": 1}
    with pytest.raises(DiscoveryError):
        parse_discovery_payload(extra_key)
    missing = {k: v for k, v in good.items() if k != "module"}
    with pytest.raises(DiscoveryError):
        parse_discovery_payload(missing)
    with pytest.raises(DiscoveryError):
        parse_discovery_payload([])
    bad_tool = {
        **good,
        "tools": [
            {
                "name": "x",
                "qualname": "x",
                "kind": "function",
                "resolution": "bogus",
                "description": "",
                "is_async": False,
                "parameters": {"type": "object", "properties": {}},
                "output_schema": None,
                "diagnostics": [],
            }
        ],
    }
    with pytest.raises(DiscoveryError) as exc:
        parse_discovery_payload(bad_tool)
    assert exc.value.path == ("tools", "0", "resolution")
    bad_diag = {
        **good,
        "diagnostics": [{"code": "x", "message": "y", "path": [], "severity": "fatal"}],
    }
    with pytest.raises(DiscoveryError) as exc:
        parse_discovery_payload(bad_diag)
    assert exc.value.path == ("diagnostics", "0", "severity")
    nan_schema = {
        **good,
        "tools": [
            {
                "name": "x",
                "qualname": "x",
                "kind": "function",
                "resolution": "attribute",
                "description": "",
                "is_async": False,
                "parameters": {
                    "type": "object",
                    "properties": {"x": {"default": float("nan")}},
                },
                "output_schema": None,
                "diagnostics": [],
            }
        ],
    }
    with pytest.raises(DiscoveryError) as exc:
        parse_discovery_payload(nan_schema)
    assert exc.value.path == ("tools", "0", "parameters")


def test_build_discovery_payload_validation() -> None:
    assert build_discovery_payload("pkg.mod") == {"module": "pkg.mod"}
    assert build_discovery_payload("pkg.mod", qualname="Tools", selection=["run"]) == {
        "module": "pkg.mod",
        "qualname": "Tools",
        "selection": ["run"],
    }
    with pytest.raises(DiscoveryError) as exc:
        build_discovery_payload("")
    assert exc.value.code == "invalid_discovery_request"
    with pytest.raises(DiscoveryError):
        build_discovery_payload("m", qualname="A..B")
    with pytest.raises(DiscoveryError) as dup:
        build_discovery_payload("m", selection=["a", "a"])
    assert dup.value.code == "duplicate_selection"
    with pytest.raises(DiscoveryError):
        build_discovery_payload("m", selection=[""])
    with pytest.raises(DiscoveryError):
        build_discovery_payload("m", selection="abc")  # type: ignore[arg-type]


def test_diagnostics_and_models_are_json_mappable(tools_payload: dict) -> None:
    result = parse_discovery_payload(tools_payload)
    assert isinstance(result.distributions[0], DistributionInfo)
    assert result.to_dict()["module"] == "pkg.tools"
    bad = result.tool("bad_kinds")
    assert bad is not None
    diag = bad.diagnostics[0]
    assert isinstance(diag, DiscoveryDiagnostic)
    assert diag.to_dict()["severity"] == "error"
    assert bad.to_dict()["name"] == "bad_kinds"
    assert json.loads(json.dumps(result.to_dict(), allow_nan=False))
    assert isinstance(bad, DiscoveredTool)
    assert isinstance(result, DiscoveryResult)

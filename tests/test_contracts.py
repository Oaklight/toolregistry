"""Public facade identity and dependency boundary."""

import ast
import importlib
from pathlib import Path

import toolregistry
from toolregistry import api
from toolregistry.contracts import SURFACE_VERSION
from toolregistry.contracts.backend import ExecutionBackend
from toolregistry.contracts.execution import ExecutionContext, ExecutionHandle
from toolregistry.executor import ExecutionHandle as LegacyHandle


def test_identity():
    assert api.ToolRegistry is toolregistry.ToolRegistry
    assert ExecutionContext is toolregistry.ExecutionContext
    assert ExecutionHandle is LegacyHandle
    assert isinstance(api.ThreadBackend(), ExecutionBackend)
    assert SURFACE_VERSION == 1


def test_exports_disjoint():
    names = set(api.__all__)
    for suffix in ("backend", "execution", "tool", "events", "permissions", "runtime"):
        module = importlib.import_module(f"toolregistry.contracts.{suffix}")
        assert not names.intersection(module.__all__)
        names.update(module.__all__)
        for name in module.__all__:
            assert hasattr(module, name)


def test_core_does_not_import_api():
    root = Path(toolregistry.__file__).parent
    for path in root.rglob("*.py"):
        if "_vendor" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                assert all(n.name != "toolregistry.api" for n in node.names), path
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "toolregistry.api", path
                if node.module == "toolregistry" or (node.level and not node.module):
                    assert all(n.name != "api" for n in node.names), path
                if node.level:
                    assert node.module != "api", path

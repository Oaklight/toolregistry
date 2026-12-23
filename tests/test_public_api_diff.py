"""Unit tests for the public-API diff used by the API compatibility CI job."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "dev" / "public_api_diff.py"
ALLOWLIST = REPO_ROOT / "scripts" / "dev" / "public_api_allowlist.json"
SRC = REPO_ROOT / "src" / "toolregistry"

#: Listed modules with no ``__all__`` of their own.  Their names are read from
#: the source instead; the report marks them as inferred.
INFERRED_SURFACE_MODULES = {
    "toolregistry.tool",
    "toolregistry.tool_registry",
    "toolregistry.parameter_models",
    "toolregistry.events",
    "toolregistry.schema_diff",
    "toolregistry.tool_wrapper",
}

#: Modules that are public but excluded from :data:`api.PUBLIC_MODULES` because
#: they need an optional dependency to import.
OPTIONAL_DEPENDENCY_MODULES = {
    "toolregistry.integrations.mcp": "imports the third-party mcp package",
}


def _module_name(path: Path) -> str:
    parts = path.relative_to(SRC.parent).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _declares_all(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in targets
        ):
            return True
        if isinstance(node, ast.ImportFrom) and any(
            imported.name == "__all__" for imported in node.names
        ):
            return True
    return False


def _load_script():
    spec = importlib.util.spec_from_file_location("public_api_diff", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load_script()


def _param(name, kind="POSITIONAL_OR_KEYWORD", required=True):
    return {"name": name, "kind": kind, "required": required}


def _export(kind="function", *params):
    return {"kind": kind, "params": list(params)}


def _surfaces(base_exports, head_exports, module="toolregistry"):
    base = {name: {"status": "absent"} for name in api.PUBLIC_MODULES}
    head = {name: {"status": "absent"} for name in api.PUBLIC_MODULES}
    base[module] = {"status": "ok", "exports": base_exports}
    head[module] = {"status": "ok", "exports": head_exports}
    return base, head


def _findings(base_exports, head_exports, module="toolregistry"):
    base, head = _surfaces(base_exports, head_exports, module)
    return api.compare(base, head)


# ---------------------------------------------------------------------------
# Synthetic base/head module cases
# ---------------------------------------------------------------------------


def test_removed_export_is_breaking():
    findings = _findings({"OldName": _export()}, {})
    assert [(finding["severity"], finding["key"]) for finding in findings] == [
        ("breaking", "toolregistry::OldName::removed")
    ]


def test_added_export_is_informational():
    findings = _findings({}, {"NewName": _export()})
    assert [(finding["severity"], finding["key"]) for finding in findings] == [
        ("info", "toolregistry::NewName::added")
    ]


def test_removed_parameter_is_breaking():
    findings = _findings(
        {"convert": _export("function", _param("old"))},
        {"convert": _export("function")},
    )
    assert [(finding["severity"], finding["key"]) for finding in findings] == [
        ("breaking", "toolregistry::convert::removed-parameter::old")
    ]


def test_added_required_parameter_is_breaking():
    findings = _findings(
        {"convert": _export("function")},
        {"convert": _export("function", _param("new_required"))},
    )
    assert [(finding["severity"], finding["param"]) for finding in findings] == [
        ("breaking", "new_required")
    ]


def test_added_optional_parameter_is_informational():
    findings = _findings(
        {"convert": _export("function")},
        {"convert": _export("function", _param("new_optional", required=False))},
    )
    assert [(finding["severity"], finding["param"]) for finding in findings] == [
        ("info", "new_optional")
    ]


def test_parameter_becoming_required_is_breaking():
    findings = _findings(
        {"convert": _export("function", _param("arg", required=False))},
        {"convert": _export("function", _param("arg", required=True))},
    )
    assert [(finding["severity"], finding["change"]) for finding in findings] == [
        ("breaking", "parameter-became-required")
    ]


def test_parameter_kind_change_is_breaking():
    findings = _findings(
        {"convert": _export("function", _param("arg"))},
        {"convert": _export("function", _param("arg", kind="KEYWORD_ONLY"))},
    )
    assert [(finding["severity"], finding["change"]) for finding in findings] == [
        ("breaking", "parameter-kind-changed")
    ]


def test_private_parameters_are_ignored():
    findings = _findings(
        {"Widget": _export("class", _param("_internal_state"))},
        {"Widget": _export("class")},
    )
    assert findings == []


def test_export_kind_change_is_breaking():
    findings = _findings({"Thing": _export("class")}, {"Thing": _export("function")})
    assert [(finding["severity"], finding["change"]) for finding in findings] == [
        ("breaking", "kind-changed")
    ]


def test_removed_module_reports_each_export():
    base, head = _surfaces({"Keep": _export()}, {"Keep": _export()})
    head["toolregistry"] = {"status": "absent"}
    findings = api.compare(base, head)
    assert [finding["key"] for finding in findings] == [
        "toolregistry::Keep::module-removed"
    ]
    assert findings[0]["severity"] == "breaking"


def test_removed_name_and_parameter_together_are_flagged_but_addition_is_not():
    """The requested base/head case, in one call."""
    findings = _findings(
        {
            "keep": _export("function", _param("kept"), _param("removed")),
            "gone": _export("function"),
        },
        {"keep": _export("function", _param("kept"))},
    )
    breaking = sorted(
        finding["key"] for finding in findings if finding["severity"] == "breaking"
    )
    info = sorted(
        finding["key"] for finding in findings if finding["severity"] == "info"
    )
    assert breaking == [
        "toolregistry::gone::removed",
        "toolregistry::keep::removed-parameter::removed",
    ]
    assert info == []

    added = _findings(
        {"keep": _export("function")},
        {"keep": _export("function"), "new": _export("function")},
    )
    assert [finding["severity"] for finding in added] == ["info"]
    assert added[0]["key"] == "toolregistry::new::added"


# ---------------------------------------------------------------------------
# Reporting and the allowlist
# ---------------------------------------------------------------------------


def test_report_passes_when_break_is_acknowledged():
    findings = _findings({"OldName": _export()}, {})
    text, status = api.report(
        findings,
        {
            "toolregistry::OldName::removed": {
                "reason": "planned",
                "target": "0.22.0",
            }
        },
        "v1",
        "HEAD",
    )
    assert status == 0
    assert "ACKNOWLEDGED BREAKS" in text
    assert "target 0.22.0" in text


def test_report_fails_when_break_is_unacknowledged():
    findings = _findings({"OldName": _export()}, {})
    text, status = api.report(findings, {}, "v1", "HEAD")
    assert status == 1
    assert "BREAKING" in text


def test_report_fails_when_acknowledged_break_has_no_reason():
    findings = _findings({"OldName": _export()}, {})
    text, status = api.report(
        findings,
        {"toolregistry::OldName::removed": {"reason": "   ", "target": "0.22.0"}},
        "v1",
        "HEAD",
    )
    assert status == 1
    assert "acknowledged without reason" in text


def test_report_fails_when_acknowledged_break_has_no_target():
    findings = _findings({"OldName": _export()}, {})
    text, status = api.report(
        findings,
        {"toolregistry::OldName::removed": {"reason": "planned", "target": ""}},
        "v1",
        "HEAD",
    )
    assert status == 1
    assert "acknowledged without target" in text


def test_report_warns_on_stale_allowlist_entries_without_strict():
    findings = _findings({}, {})
    stale = {"toolregistry::Gone::removed": {"reason": "stale", "target": "0.22.0"}}
    text, status = api.report(findings, stale, "v1", "HEAD")
    assert status == 0
    assert "STALE ALLOWLIST ENTRIES" in text
    _text, status = api.report(findings, stale, "v1", "HEAD", strict=True)
    assert status == 1


def test_checked_in_allowlist_entries_are_complete():
    data = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    for entry in data["acknowledged"]:
        assert entry["key"].count("::") >= 2
        assert entry["reason"].strip()
        assert entry["target"].strip()


def test_inferred_surface_is_reported():
    base, head = _surfaces({"f": _export()}, {"f": _export()})
    base["toolregistry"]["source"] = "declared"
    head["toolregistry"]["source"] = "inferred"
    findings = api.compare(base, head)
    assert [finding["key"] for finding in findings] == [
        "toolregistry::<module>::surface-inferred"
    ]


def test_inferred_surface_sees_constants_and_intra_package_reexports(tmp_path):
    """No ``__all__`` means reachability, not just definitions."""
    package = tmp_path / "inferred_surface_fixture"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "defs.py").write_text(
        "\n\n".join(
            [
                "MAX_ENTRIES = 3",
                "logger = object()",
                "",
                "def helper():",
                "    return 1",
                "",
                "class Widget:",
                "    pass",
            ]
        ),
        encoding="utf-8",
    )
    (package / "surface.py").write_text(
        "\n".join(
            [
                "import os",
                "from typing import Any",
                "from .defs import MAX_ENTRIES, Widget, helper",
                "OWN_LIMIT = 5",
            ]
        ),
        encoding="utf-8",
    )
    import sys

    sys.path.insert(0, str(tmp_path))
    try:
        module = importlib.import_module("inferred_surface_fixture.surface")
        names = api._inferred_names(module, "inferred_surface_fixture.surface")
    finally:
        sys.path.remove(str(tmp_path))
        for name in ("inferred_surface_fixture.surface", "inferred_surface_fixture"):
            sys.modules.pop(name, None)

    assert names == ["MAX_ENTRIES", "OWN_LIMIT", "Widget", "helper"]


# ---------------------------------------------------------------------------
# Tag selection and the checked-in module list
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        # The list is version-sorted, so dev tags appear above stable ones.
        (["v0.22.0.dev4", "v0.22.0.dev3", "v0.21.0", "v0.20.1"], "v0.21.0"),
        (["v0.22.0rc1", "v0.21.0"], "v0.21.0"),
        (["v1.0.0-beta", "v0.21.0"], "v0.21.0"),
        (["v0.22.0.dev4", "v0.22.0rc1"], None),
        (["v0.21.0", "v0.20.1"], "v0.21.0"),
        ([" v0.21.0\n"], "v0.21.0"),
        ([], None),
    ],
)
def test_select_stable_tag_ignores_prereleases(tags, expected):
    """A dev or rc tag must never be used as the stable baseline."""
    assert api.select_stable_tag(tags) == expected


@pytest.mark.parametrize("module_name", api.PUBLIC_MODULES)
def test_public_module_is_importable(module_name):
    """A typo in PUBLIC_MODULES would otherwise be skipped silently."""
    importlib.import_module(module_name)


def test_public_modules_are_unique():
    assert len(api.PUBLIC_MODULES) == len(set(api.PUBLIC_MODULES))


def test_top_level_modules_with_all_are_listed():
    # A leading underscore marks an implementation module (``_http``,
    # ``_names``); it may declare ``__all__`` for a public facade to re-export,
    # but it is not itself part of the compared surface.
    declared = {
        name
        for name in (
            _module_name(path) for path in SRC.glob("*.py") if _declares_all(path)
        )
        if not name.rpartition(".")[2].startswith("_")
    }
    missing = declared - set(api.PUBLIC_MODULES)
    assert not missing, (
        f"Top-level modules with __all__ are not covered: {sorted(missing)}"
    )


def test_every_listed_module_is_public_or_inferred():
    """Each listed module is either declared or intentionally inferred."""
    for module_name in api.PUBLIC_MODULES:
        module = importlib.import_module(module_name)
        if getattr(module, "__all__", None) is None:
            assert module_name in INFERRED_SURFACE_MODULES, (
                f"{module_name} has no __all__ and is not recorded as inferred; "
                "add __all__ or update INFERRED_SURFACE_MODULES"
            )


def test_optional_dependency_modules_are_not_listed():
    for module_name in OPTIONAL_DEPENDENCY_MODULES:
        assert module_name not in api.PUBLIC_MODULES


# ---------------------------------------------------------------------------
# End-to-end over two synthetic source trees
# ---------------------------------------------------------------------------


def _write_tree(root: Path, init: str) -> Path:
    package = root / "src" / "toolregistry"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(init, encoding="utf-8")
    return root


def test_dump_and_compare_two_synthetic_trees(tmp_path):
    """A removed name and parameter are flagged; an addition is not."""
    base = _write_tree(
        tmp_path / "base",
        "\n".join(
            [
                '__all__ = ["keep", "gone"]',
                "",
                "def keep(kept, removed):",
                "    return kept",
                "",
                "def gone():",
                "    return None",
            ]
        ),
    )
    head = _write_tree(
        tmp_path / "head",
        "\n".join(
            [
                '__all__ = ["keep", "added"]',
                "",
                "def keep(kept):",
                "    return kept",
                "",
                "def added():",
                "    return None",
            ]
        ),
    )

    findings = api.compare(api.dump_in_subprocess(base), api.dump_in_subprocess(head))
    breaking = sorted(
        finding["key"] for finding in findings if finding["severity"] == "breaking"
    )
    info = sorted(
        finding["key"] for finding in findings if finding["severity"] == "info"
    )
    assert breaking == [
        "toolregistry::gone::removed",
        "toolregistry::keep::removed-parameter::removed",
    ]
    assert "toolregistry::added::added" in info


def test_script_runs_end_to_end_and_exits_nonzero_on_a_break(tmp_path):
    base = _write_tree(
        tmp_path / "base", '__all__ = ["gone"]\n\ndef gone():\n    return None\n'
    )
    head = _write_tree(tmp_path / "head", "__all__ = []\n")
    allowlist = tmp_path / "allowlist.json"
    allowlist.write_text('{"acknowledged": []}', encoding="utf-8")
    argv = [
        "--base",
        str(base),
        "--head",
        str(head),
        "--allowlist",
        str(allowlist),
    ]
    assert api.main(argv) == 1


def test_admin_dependencies_are_public():
    """The names the server's admin panel imports resolve from public paths."""
    import toolregistry
    from toolregistry.integrations import openapi

    assert "AsyncRuntime" in toolregistry.__all__
    assert "qualified_tool_name" in toolregistry.__all__
    assert "operation_id" in openapi.__all__
    assert toolregistry.qualified_tool_name("add", "calc", "-") == "calc-add"
    assert openapi.operation_id({"operationId": "getX"}, "/x", "get") == "getX"
    assert openapi.operation_id({}, "/a/b", "get") == "get__a_b"
    # The private spelling keeps working for callers that imported it.
    from toolregistry.integrations.openapi.integration import _operation_id

    assert _operation_id is openapi.operation_id


@pytest.mark.parametrize(
    ("alias", "target", "attribute"),
    [
        (
            "toolregistry.execution_log",
            "toolregistry.executor.execution_log",
            "warning_collector",
        ),
        (
            "toolregistry.result_store",
            "toolregistry.executor.result_store",
            "ResultStore",
        ),
    ],
)
def test_moved_module_keeps_a_deprecated_alias(alias, target, attribute):
    """Modules moved in 0.22 stay importable through 0.23."""
    importlib.reload(importlib.import_module(target))
    with pytest.warns(DeprecationWarning, match="removed in 0.23"):
        module = importlib.import_module(alias)
    assert getattr(module, attribute) is getattr(
        importlib.import_module(target), attribute
    )
    assert module.__name__ == target

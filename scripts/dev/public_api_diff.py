#!/usr/bin/env python3
"""Compare the public API surface of the latest stable release with this tree.

A tree's surface is the set of names each public module exports plus the
parameter list of every callable or class it exports.  A module that declares
``__all__`` uses it; otherwise the reachable public names are used and the
report marks that surface as *inferred*.  "Reachable" is read from the source
at module level: classes and functions defined there, UPPER_CASE constants,
and names imported from another ``toolregistry`` module (a re-export).  A name
imported from the standard library or a third party is not surface, and
neither is an imported module object.

Scope limits: only module-level names and the constructor signature of an
exported class are compared — methods and other attributes on a class are not.
The module list is deliberately explicit, so packages that are not listed are
out of scope.  Every module in :data:`PUBLIC_MODULES` must be importable with
the core dependencies alone: the protocol integrations that need an optional
extra (``toolregistry.integrations.mcp``) are excluded, and the workflow
installs the extras only because the core's own tests need them.

The two trees are imported in separate subprocesses, so module state cannot
leak between them.

A change is **breaking** when a public name disappears, an export changes kind,
a parameter disappears, a new parameter is required, or a parameter changes
kind or becomes required.  Additions, optional parameters and relaxed
requirements are reported for information only.

Every breaking finding must be acknowledged in
``scripts/dev/public_api_allowlist.json``; otherwise the check exits 1.  A
breaking change is either a mistake (keep the old name as a deprecated alias
until its removal window) or an intentional removal that has to be written
down.  Each allowlist entry names the release that introduced the break in its
``target`` field, so a reader can tell an old, still-relevant removal from one
that has drifted.

Usage::

    python scripts/dev/public_api_diff.py                 # latest tag -> HEAD
    python scripts/dev/public_api_diff.py --base-ref v0.21.0
    python scripts/dev/public_api_diff.py --base /tmp/stable
    python scripts/dev/public_api_diff.py --json
    python scripts/dev/public_api_diff.py --strict  # fail on stale allowlist entries
"""

from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve()
DEFAULT_ALLOWLIST = Path(__file__).with_name("public_api_allowlist.json")

#: Only a bare ``vMAJOR.MINOR.PATCH`` tag is a stable release.  Anchored with
#: ``fullmatch`` so ``v0.22.0.dev4``, ``v0.22.0rc1`` and ``v1.0.0-beta`` never
#: qualify.
STABLE_TAG_RE = re.compile(r"v\d+\.\d+\.\d+")

#: Modules whose declared or inferred surface is part of the supported public
#: API.  The list is deliberately explicit: importing every module under the
#: package would pull in optional integrations and internal helpers.  A module
#: without ``__all__`` falls back to the names reachable at module scope
#: (definitions, UPPER_CASE constants and intra-package re-exports), and the
#: report labels that surface as inferred.
#:
#: ``toolregistry.integrations.mcp`` is intentionally absent: it imports the
#: third-party ``mcp`` package at module scope, so it is not part of the
#: surface a plain ``pip install toolregistry`` provides.  ``native``,
#: ``openapi`` and ``langchain`` have no optional dependency and are listed.
PUBLIC_MODULES: tuple[str, ...] = (
    "toolregistry",
    "toolregistry.api",
    "toolregistry.contracts",
    "toolregistry.contracts.execution",
    "toolregistry.contracts.backend",
    "toolregistry.contracts.tool",
    "toolregistry.contracts.events",
    "toolregistry.contracts.permissions",
    "toolregistry.contracts.runtime",
    "toolregistry.utils",
    "toolregistry.tool",
    "toolregistry.tool_registry",
    "toolregistry.parameter_models",
    "toolregistry.errors",
    "toolregistry.events",
    "toolregistry.schema_diff",
    "toolregistry.netpolicy",
    "toolregistry.tool_wrapper",
    "toolregistry.llm",
    "toolregistry.integrations.native",
    "toolregistry.integrations.openapi",
    "toolregistry.integrations.langchain",
)


# ---------------------------------------------------------------------------
# Source roots and the surface dump (runs in a subprocess against one tree)
# ---------------------------------------------------------------------------


def _src_root(root: Path) -> Path:
    """The ``src`` import root of the checkout at *root*.

    Raises:
        SystemExit: *root* does not contain ``src/toolregistry``.
    """
    src = (root / "src").resolve()
    if not (src / "toolregistry").is_dir():
        raise SystemExit(f"{root} does not look like a toolregistry source tree")
    return src


def _describe(obj: object) -> dict:
    if inspect.isclass(obj):
        kind = "class"
    elif callable(obj):
        kind = "function"
    else:
        return {"kind": "other", "params": None}
    try:
        signature = inspect.signature(obj)
    except (TypeError, ValueError):
        return {"kind": kind, "params": None}
    params = []
    for param in signature.parameters.values():
        params.append(
            {
                "name": param.name,
                "kind": str(param.kind),
                "required": (
                    param.default is inspect.Parameter.empty
                    and param.kind
                    not in (
                        inspect.Parameter.VAR_POSITIONAL,
                        inspect.Parameter.VAR_KEYWORD,
                    )
                ),
            }
        )
    return {"kind": kind, "params": params}


def _bound_names(target: ast.expr) -> list[str]:
    """Names bound by an assignment target, including tuple unpacking."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for element in target.elts:
            names.extend(_bound_names(element))
        return names
    return []


def _inferred_names(module: object, module_name: str) -> list[str]:
    """Public surface of a module that declares no ``__all__``.

    The surface is what a caller can reach at module scope and that belongs to
    this package:

    * classes and functions defined in the module;
    * module-level UPPER_CASE constants (``DEFAULT_MAX_TOOL_RESPONSE_BYTES``);
      and
    * names imported from another ``toolregistry`` module — a deliberate
      re-export such as ``tool.ToolMetadata``.

    Imported stdlib/third-party names (``Any``, ``dataclass``) and imported
    module objects are implementation imports, not API.
    """
    source = inspect.getsourcefile(module)
    if source is None or not Path(source).is_file():
        return []
    tree = ast.parse(Path(source).read_text(encoding="utf-8"))
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            bound.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                # ``logger = get_logger()`` is module state; a constant is API.
                bound.update(name for name in _bound_names(target) if name.isupper())
        elif isinstance(node, ast.ImportFrom):
            intra_package = node.level > 0 or (node.module or "").startswith(
                "toolregistry"
            )
            if intra_package:
                for alias in node.names:
                    if alias.name != "*":
                        bound.add(alias.asname or alias.name)
    return sorted(
        name
        for name in bound
        if not name.startswith("_")
        and name in vars(module)
        and not inspect.ismodule(vars(module)[name])
    )


def dump_surface(root: Path) -> dict:
    """Import the tree at *root* and describe its public surface."""
    src = _src_root(root)
    # The tree's root goes to the front of ``sys.path``; this ordering is what
    # makes the dump measure *root* and not an installed copy.  The origin
    # check below is a backstop for a shadow inside the checkout itself.
    sys.path.insert(0, str(src))

    import toolregistry  # noqa: PLC0415

    origin = Path(toolregistry.__file__).resolve()
    if not origin.is_relative_to(src / "toolregistry"):
        raise SystemExit(f"imported toolregistry from {origin}, expected under {src}")

    result: dict[str, dict] = {}
    for module_name in PUBLIC_MODULES:
        try:
            module = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            result[module_name] = {"status": "absent", "error": str(exc)}
            continue
        except Exception as exc:  # noqa: BLE001 - reported to the user
            result[module_name] = {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
            }
            continue
        declared = getattr(module, "__all__", None)
        if declared is None:
            # No ``__all__`` does not mean no surface: fall back to the public
            # names reachable at module scope.  ``__module__`` alone would miss
            # two shapes that users can reach: an imported alias (its
            # ``__module__`` is the defining module) and a constant (data has
            # no ``__module__``).  The source is the only place both are
            # visible.
            names = _inferred_names(module, module_name)
            source = "inferred"
        else:
            names = declared
            source = "declared"
        result[module_name] = {
            "status": "ok",
            "source": source,
            "exports": {name: _describe(getattr(module, name, None)) for name in names},
        }
    check_dump_complete(result, PUBLIC_MODULES, str(root))
    return result


def dump_in_subprocess(root: Path) -> dict:
    """Import *root* in a clean process so two trees never share module state."""
    env = dict(os.environ)
    # Override rather than extend: a ``PYTHONPATH`` that carries the head's
    # ``src`` must not leak into the base import.
    env["PYTHONPATH"] = str(_src_root(root))
    with tempfile.TemporaryDirectory(prefix="toolregistry-api-cwd-") as cwd:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--dump", str(root)],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "unknown error"
        raise SystemExit(f"surface dump failed for {root}:\n{detail}")
    return json.loads(proc.stdout)


def check_dump_complete(surface: dict, modules: Iterable[str], label: str) -> None:
    """Fail unless *surface* holds exactly one entry per module in *modules*.

    The dump runs in a subprocess; this check, in the parent, proves that the
    comparison covers every listed module and nothing else.
    """
    expected = tuple(modules)
    if len(surface) != len(expected) or set(surface) != set(expected):
        missing = sorted(set(expected) - set(surface))
        extra = sorted(set(surface) - set(expected))
        raise SystemExit(
            f"the surface dump of {label} has {len(surface)} modules, the list"
            f" names {len(expected)} (missing {missing}, extra {extra})"
        )


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _finding(
    severity: str,
    module: str,
    name: str,
    change: str,
    param: str | None = None,
    detail: str = "",
) -> dict:
    parts = [module, name, change]
    if param:
        parts.append(param)
    return {
        "severity": severity,
        "module": module,
        "name": name,
        "change": change,
        "param": param,
        "detail": detail,
        "key": "::".join(parts),
    }


def _compare_export(module: str, name: str, base: dict, head: dict) -> list[dict]:
    if base["kind"] != head["kind"]:
        return [
            _finding(
                "breaking",
                module,
                name,
                "kind-changed",
                detail=f"{base['kind']} -> {head['kind']}",
            )
        ]
    base_params = base.get("params")
    head_params = head.get("params")
    if base_params is None or head_params is None:
        return []

    findings = []
    # A leading underscore marks implementation state, not API.
    base_by_name = {
        param["name"]: param
        for param in base_params
        if not param["name"].startswith("_")
    }
    head_by_name = {
        param["name"]: param
        for param in head_params
        if not param["name"].startswith("_")
    }

    for param in sorted(set(base_by_name) - set(head_by_name)):
        findings.append(_finding("breaking", module, name, "removed-parameter", param))
    for param in sorted(set(head_by_name) - set(base_by_name)):
        spec = head_by_name[param]
        severity = "breaking" if spec["required"] else "info"
        change = (
            "added-required-parameter"
            if spec["required"]
            else "added-optional-parameter"
        )
        findings.append(_finding(severity, module, name, change, param))
    for param in sorted(set(base_by_name) & set(head_by_name)):
        base_spec = base_by_name[param]
        head_spec = head_by_name[param]
        if base_spec["kind"] != head_spec["kind"]:
            findings.append(
                _finding(
                    "breaking",
                    module,
                    name,
                    "parameter-kind-changed",
                    param,
                    detail=f"{base_spec['kind']} -> {head_spec['kind']}",
                )
            )
        elif not base_spec["required"] and head_spec["required"]:
            findings.append(
                _finding("breaking", module, name, "parameter-became-required", param)
            )
        elif base_spec["required"] and not head_spec["required"]:
            findings.append(
                _finding("info", module, name, "parameter-became-optional", param)
            )
    return findings


def compare(base: dict, head: dict) -> list[dict]:
    """Compare two surface dumps, each keyed by its tree's module list."""
    findings: list[dict] = []
    for module in [*base, *(name for name in head if name not in base)]:
        base_entry = base.get(module, {"status": "absent"})
        head_entry = head.get(module, {"status": "absent"})
        base_status = base_entry["status"]
        head_status = head_entry["status"]

        if "error" in (base_status, head_status):
            findings.append(
                _finding(
                    "error",
                    module,
                    "<module>",
                    "import-failed",
                    detail=base_entry.get("error") or head_entry.get("error", ""),
                )
            )
            continue
        if base_status == "absent" and head_status == "absent":
            continue
        if base_status == "absent":
            findings.append(_finding("info", module, "<module>", "module-added"))
            continue
        if head_status == "absent":
            for name in base_entry.get("exports", {}):
                findings.append(
                    _finding(
                        "breaking",
                        module,
                        name,
                        "module-removed",
                        detail=f"{module} is not in the head tree",
                    )
                )
            continue
        if base_status != head_status:
            continue

        if "inferred" in (base_entry.get("source"), head_entry.get("source")):
            findings.append(_finding("info", module, "<module>", "surface-inferred"))

        base_exports = base_entry["exports"]
        head_exports = head_entry["exports"]
        for name in sorted(set(base_exports) - set(head_exports)):
            findings.append(_finding("breaking", module, name, "removed"))
        for name in sorted(set(head_exports) - set(base_exports)):
            findings.append(_finding("info", module, name, "added"))
        for name in sorted(set(base_exports) & set(head_exports)):
            findings.extend(
                _compare_export(module, name, base_exports[name], head_exports[name])
            )
    return findings


# ---------------------------------------------------------------------------
# Allowlist, reporting, entry point
# ---------------------------------------------------------------------------


def load_allowlist(path: Path) -> dict[str, dict]:
    """Map each acknowledged finding key to its reason and target release."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        entry["key"]: {
            "reason": entry.get("reason", ""),
            "target": entry.get("target", ""),
        }
        for entry in data.get("acknowledged", [])
    }


def select_stable_tag(tags: Iterable[str]) -> str | None:
    """Return the first stable ``vX.Y.Z`` tag in *tags*, or ``None``.

    Pre-release spellings (``v0.22.0.dev4``, ``v0.22.0rc1``, ``v1.0.0-beta``)
    are not stable and never match: :data:`STABLE_TAG_RE` is anchored with
    ``fullmatch``, so the suffix has to be absent.
    """
    for value in tags:
        tag = value.strip()
        if STABLE_TAG_RE.fullmatch(tag):
            return tag
    return None


def latest_stable_tag() -> str:
    proc = subprocess.run(
        ["git", "tag", "--sort=-v:refname"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    tag = select_stable_tag(proc.stdout.splitlines())
    if tag is None:
        raise SystemExit("no stable vX.Y.Z tag found")
    return tag


def _describe_finding(finding: dict) -> str:
    where = f"{finding['module']}.{finding['name']}"
    change = finding["change"].replace("-", " ")
    if finding["param"]:
        change += f" {finding['param']!r}"
    if finding["detail"]:
        change += f" ({finding['detail']})"
    return f"{where}: {change}"


def _classify_findings(
    findings: list[dict], allowlist: dict[str, dict]
) -> tuple[list[dict], list[dict], list[dict], list[dict], list[dict]]:
    """Split findings into breaking, acknowledged, errors, inferred and info."""
    for finding in findings:
        finding["acknowledged"] = finding["key"] in allowlist

    breaking: list[dict] = []
    acknowledged: list[dict] = []
    incomplete: list[tuple[dict, str]] = []
    for finding in findings:
        if finding["severity"] != "breaking":
            continue
        entry = allowlist.get(finding["key"])
        if entry is None:
            breaking.append(finding)
        elif not entry["reason"].strip():
            # An entry without a written reason is not an acknowledgement: the
            # point of the file is the justification, so a blank reason fails.
            finding["acknowledged"] = False
            incomplete.append((finding, "reason"))
        elif not entry["target"].strip():
            # The target names the release that introduced the break, so a
            # reader can tell an old removal from one that should be cleaned up.
            finding["acknowledged"] = False
            incomplete.append((finding, "target"))
        else:
            acknowledged.append(finding)

    errors = [finding for finding in findings if finding["severity"] == "error"]
    errors.extend(
        {
            **finding,
            "severity": "error",
            "change": f"acknowledged-without-{field}",
            "detail": f"allowlist entry has no {field}",
            "acknowledged": False,
        }
        for finding, field in incomplete
    )
    inferred = [
        finding for finding in findings if finding["change"] == "surface-inferred"
    ]
    info = [
        finding
        for finding in findings
        if finding["severity"] == "info" and finding["change"] != "surface-inferred"
    ]
    return breaking, acknowledged, errors, inferred, info


def report(
    findings: list[dict],
    allowlist: dict[str, dict],
    base_label: str,
    head_label: str,
    *,
    strict: bool = False,
) -> tuple[str, int]:
    breaking, acknowledged, errors, inferred, info = _classify_findings(
        findings, allowlist
    )

    lines = [f"Public API diff: {base_label} -> {head_label}", ""]
    if errors:
        lines.append(f"ERRORS ({len(errors)})")
        lines.extend(f"  - {_describe_finding(finding)}" for finding in errors)
        lines.append("")
    if breaking:
        lines.append(f"BREAKING — {len(breaking)} unacknowledged")
        for finding in breaking:
            lines.append(f"  - {_describe_finding(finding)}")
        lines.append("")
        lines.append(
            "  Keep the old name or parameter as a deprecated alias until its"
            " removal window,"
        )
        lines.append(
            "  or record an intentional break in scripts/dev/public_api_allowlist.json:"
        )
        for finding in breaking:
            lines.append(
                f'    {{"key": "{finding["key"]}", "reason": "...", "target": "..."}}'
            )
        lines.append("")
    if acknowledged:
        lines.append(f"ACKNOWLEDGED BREAKS ({len(acknowledged)})")
        for finding in acknowledged:
            entry = allowlist[finding["key"]]
            lines.append(
                f"  - {_describe_finding(finding)} — {entry['reason']}"
                f" (target {entry['target']})"
            )
        lines.append("")
    if inferred:
        lines.append(f"INFERRED SURFACES ({len(inferred)})")
        lines.append(
            "  These modules declare no __all__; the names they define are compared."
        )
        lines.extend(f"  - {finding['module']}" for finding in inferred)
        lines.append("")
    if info:
        lines.append(f"INFORMATIONAL CHANGES ({len(info)})")
        by_module: dict[str, list[str]] = {}
        for finding in info:
            by_module.setdefault(finding["module"], []).append(
                finding["name"]
                if not finding["param"]
                else f"{finding['name']}({finding['param']})"
            )
        for module in sorted(by_module):
            lines.append(f"  {module}: {', '.join(sorted(by_module[module]))}")
        lines.append("")

    stale = set(allowlist) - {finding["key"] for finding in findings}
    if stale:
        lines.append(f"STALE ALLOWLIST ENTRIES ({len(stale)})")
        lines.extend(f"  - {key}" for key in sorted(stale))
        lines.append("  Remove an entry once its break no longer appears.")
        lines.append("")

    lines.append(
        f"{len(breaking)} breaking change(s) need attention;"
        f" {len(acknowledged)} acknowledged, {len(info)} informational."
    )
    return "\n".join(lines), 1 if (breaking or errors or (stale and strict)) else 0


def _make_base(args: argparse.Namespace) -> tuple[Path, str, str | None]:
    if args.base:
        return Path(args.base).resolve(), str(Path(args.base).resolve()), None
    ref = args.base_ref or latest_stable_tag()
    tmp = tempfile.mkdtemp(prefix="toolregistry-api-base-")
    subprocess.run(
        ["git", "worktree", "add", "--detach", tmp, ref],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(tmp), ref, tmp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="directory of the base source tree")
    parser.add_argument(
        "--base-ref",
        help="git ref to check out as the base (default: latest stable vX.Y.Z tag)",
    )
    parser.add_argument("--head", default=".", help="directory of the head tree")
    parser.add_argument(
        "--allowlist", default=str(DEFAULT_ALLOWLIST), help="acknowledged-break list"
    )
    parser.add_argument("--json", action="store_true", help="emit findings as JSON")
    parser.add_argument(
        "--github-summary",
        action="store_true",
        help="also append the report to $GITHUB_STEP_SUMMARY",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail on stale allowlist entries (release verification)",
    )
    parser.add_argument("--dump", metavar="ROOT", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.dump:
        print(json.dumps(dump_surface(Path(args.dump)), sort_keys=True))
        return 0

    base_root, base_label, cleanup = _make_base(args)
    head_root = Path(args.head).resolve()
    try:
        base_surface = dump_in_subprocess(base_root)
        head_surface = dump_in_subprocess(head_root)
    finally:
        if cleanup:
            subprocess.run(
                ["git", "worktree", "remove", "--force", cleanup],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )

    findings = compare(base_surface, head_surface)
    if args.json:
        allowlist = load_allowlist(Path(args.allowlist))
        for finding in findings:
            finding["acknowledged"] = finding["key"] in allowlist
        print(json.dumps(findings, indent=2, sort_keys=True))
        return (
            1
            if any(
                finding["severity"] in ("breaking", "error")
                and not finding["acknowledged"]
                for finding in findings
            )
            else 0
        )

    text, status = report(
        findings,
        load_allowlist(Path(args.allowlist)),
        base_label,
        str(head_root),
        strict=args.strict,
    )
    print(text)
    if args.github_summary:
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write(text + "\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())

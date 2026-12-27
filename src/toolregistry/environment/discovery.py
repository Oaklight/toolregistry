"""Host-side target discovery, validation and callable selection.

The target interpreter inspects its own modules through
:mod:`toolregistry.executor._environment_discovery` and returns a JSON
mapping (schema version 1).  This module validates that mapping on the host,
exposes structured diagnostics, and selects the callables an operator
explicitly chose.  It never imports the target module in the host process.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from ..executor._environment_discovery import SCHEMA_VERSION

_ERROR = "error"
_WARNING = "warning"
_VALID_SEVERITIES = frozenset({_ERROR, _WARNING})
_VALID_RESOLUTIONS = frozenset({"attribute", "instance_method"})


class DiscoveryError(ValueError):
    """Raised when discovery fails or a selection cannot be registered.

    Attributes:
        code: Stable machine-readable error code.
        path: Path segments locating the problem.
        diagnostics: Structured diagnostics associated with the failure.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "discovery_error",
        path: Sequence[str] = (),
        diagnostics: Sequence[DiscoveryDiagnostic] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.path = tuple(str(part) for part in path)
        self.diagnostics = tuple(diagnostics)


@dataclass(frozen=True, slots=True)
class DistributionInfo:
    """One standard distribution inventory entry in the target environment."""

    name: str
    version: str


@dataclass(frozen=True, slots=True)
class DiscoveryDiagnostic:
    """Structured discovery diagnostic for one callable or module."""

    code: str
    message: str
    path: tuple[str, ...] = ()
    severity: str = _ERROR

    @property
    def is_error(self) -> bool:
        """Whether this diagnostic blocks registration."""
        return self.severity == _ERROR

    def to_dict(self) -> dict[str, Any]:
        """Return the JSON mapping for this diagnostic."""
        return {
            "code": self.code,
            "message": self.message,
            "path": list(self.path),
            "severity": self.severity,
        }


@dataclass(frozen=True, slots=True)
class DiscoveredTool:
    """One callable discovered in the target interpreter.

    Attributes:
        name: Selection name relative to the inspected target.
        qualname: Module-relative call path resolved by the worker.
        kind: ``function``, ``method``, ``staticmethod``, ``classmethod`` or
            ``callable``.
        resolution: ``attribute`` for a direct attribute lookup or
            ``instance_method`` for a class method needing a worker-held
            instance.
        description: Raw docstring from the target callable.
        is_async: Whether the target callable is a coroutine function.
        parameters: JSON Schema for keyword arguments.
        output_schema: Optional derived return-value schema.
        diagnostics: Diagnostics reported for this callable.
    """

    name: str
    qualname: str
    kind: str
    resolution: str
    description: str
    is_async: bool
    parameters: dict[str, Any]
    output_schema: dict[str, Any] | None
    diagnostics: tuple[DiscoveryDiagnostic, ...] = field(default=())

    @property
    def errors(self) -> tuple[DiscoveryDiagnostic, ...]:
        """Error-level diagnostics, which block registration."""
        return tuple(d for d in self.diagnostics if d.is_error)

    @property
    def warnings(self) -> tuple[DiscoveryDiagnostic, ...]:
        """Non-blocking diagnostics."""
        return tuple(d for d in self.diagnostics if not d.is_error)

    @property
    def supported(self) -> bool:
        """Whether this callable can be registered without unsupported parts."""
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON mapping for this descriptor."""
        return {
            "name": self.name,
            "qualname": self.qualname,
            "kind": self.kind,
            "resolution": self.resolution,
            "description": self.description,
            "is_async": self.is_async,
            "parameters": copy.deepcopy(self.parameters),
            "output_schema": copy.deepcopy(self.output_schema),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    """Validated output of one target-environment discovery request."""

    module: str
    module_file: str | None
    qualname: str | None
    distributions: tuple[DistributionInfo, ...]
    tools: tuple[DiscoveredTool, ...]
    diagnostics: tuple[DiscoveryDiagnostic, ...] = field(default=())
    schema_version: int = SCHEMA_VERSION

    @property
    def errors(self) -> tuple[DiscoveryDiagnostic, ...]:
        """Module-level error diagnostics."""
        return tuple(d for d in self.diagnostics if d.is_error)

    @property
    def warnings(self) -> tuple[DiscoveryDiagnostic, ...]:
        """Module-level warning diagnostics."""
        return tuple(d for d in self.diagnostics if not d.is_error)

    @property
    def supported_tools(self) -> tuple[DiscoveredTool, ...]:
        """Discovered tools without blocking diagnostics."""
        return tuple(t for t in self.tools if t.supported)

    def tool(self, name: str) -> DiscoveredTool | None:
        """Return the discovered tool named *name*, or ``None``."""
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON mapping for this result."""
        return {
            "schema_version": self.schema_version,
            "module": self.module,
            "module_file": self.module_file,
            "qualname": self.qualname,
            "distributions": [
                {"name": d.name, "version": d.version} for d in self.distributions
            ],
            "tools": [tool.to_dict() for tool in self.tools],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }


# ---------------------------------------------------------------------------
# Request construction and response validation
# ---------------------------------------------------------------------------


def _payload_error(message: str, path: Sequence[str] = ()) -> DiscoveryError:
    return DiscoveryError(message, code="invalid_discovery_payload", path=path)


def _non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def build_discovery_payload(
    module: str,
    *,
    qualname: str | None = None,
    selection: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build and validate a discovery request payload.

    Args:
        module: Dotted target module name.
        qualname: Optional dotted attribute path relative to *module*.
        selection: Optional explicit list of callable names relative to the
            target.  ``None`` discovers every public callable.

    Returns:
        JSON-serializable payload mapping with only the supplied keys.

    Raises:
        DiscoveryError: If an input is malformed.
    """
    if not _non_empty_string(module) or not module.strip():
        raise DiscoveryError(
            "'module' must be a non-empty string",
            code="invalid_discovery_request",
            path=["module"],
        )
    payload: dict[str, Any] = {"module": module}
    if qualname is not None:
        if not _non_empty_string(qualname) or not qualname.strip():
            raise DiscoveryError(
                "'qualname' must be a non-empty string when provided",
                code="invalid_discovery_request",
                path=["qualname"],
            )
        if any(part == "" for part in qualname.split(".")):
            raise DiscoveryError(
                f"'qualname' {qualname!r} contains an empty segment",
                code="invalid_discovery_request",
                path=["qualname"],
            )
        payload["qualname"] = qualname
    if selection is not None:
        if isinstance(selection, (str, bytes)) or not isinstance(selection, Sequence):
            raise DiscoveryError(
                "'selection' must be a sequence of callable names",
                code="invalid_discovery_request",
                path=["selection"],
            )
        names: list[str] = []
        seen: set[str] = set()
        for index, item in enumerate(selection):
            if not _non_empty_string(item):
                raise DiscoveryError(
                    "selection entries must be non-empty strings",
                    code="invalid_discovery_request",
                    path=["selection", str(index)],
                )
            if item in seen:
                raise DiscoveryError(
                    f"duplicate selection entry {item!r}",
                    code="duplicate_selection",
                    path=["selection", item],
                )
            seen.add(item)
            names.append(item)
        payload["selection"] = names
    return payload


def _expect_keys(
    mapping: Mapping[str, Any],
    required: set[str],
    optional: set[str],
    path: list[str],
) -> None:
    allowed = required | optional
    missing = sorted(required - mapping.keys())
    if missing:
        raise _payload_error(
            f"missing required keys: {', '.join(missing)}",
            [*path, missing[0]],
        )
    unknown = sorted(mapping.keys() - allowed)
    if unknown:
        raise _payload_error(f"unexpected key {unknown[0]!r}", [*path, str(unknown[0])])


def _parse_diagnostic(raw: Any, path: list[str]) -> DiscoveryDiagnostic:
    if not isinstance(raw, dict):
        raise _payload_error("diagnostic must be an object", path)
    _expect_keys(
        raw,
        {"code", "message", "path", "severity"},
        set(),
        path,
    )
    code = raw["code"]
    message = raw["message"]
    diag_path = raw["path"]
    severity = raw["severity"]
    if not _non_empty_string(code):
        raise _payload_error(
            "diagnostic code must be a non-empty string", [*path, "code"]
        )
    if not isinstance(message, str):
        raise _payload_error("diagnostic message must be a string", [*path, "message"])
    if not isinstance(diag_path, list) or not all(
        isinstance(part, str) for part in diag_path
    ):
        raise _payload_error(
            "diagnostic path must be a list of strings", [*path, "path"]
        )
    if severity not in _VALID_SEVERITIES:
        raise _payload_error(
            f"diagnostic severity must be one of {sorted(_VALID_SEVERITIES)}",
            [*path, "severity"],
        )
    return DiscoveryDiagnostic(
        code=code,
        message=message,
        path=tuple(diag_path),
        severity=severity,
    )


def _parse_diagnostics(raw: Any, path: list[str]) -> tuple[DiscoveryDiagnostic, ...]:
    if not isinstance(raw, list):
        raise _payload_error("diagnostics must be a list", path)
    parsed = []
    for index, item in enumerate(raw):
        parsed.append(_parse_diagnostic(item, [*path, str(index)]))
    return tuple(parsed)


def _require_json_mapping(value: Any, path: list[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _payload_error(f"{label} must be an object", path)
    try:
        encoded = json.dumps(value, allow_nan=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise _payload_error(f"{label} is not a valid JSON value: {exc}", path) from exc
    if not isinstance(value, dict):
        raise _payload_error(f"{label} must be a JSON object", path)
    # Re-decode so callers own a plain JSON-typed copy.
    return json.loads(encoded)


def _parse_tool(raw: Any, index: int) -> DiscoveredTool:
    path = ["tools", str(index)]
    if not isinstance(raw, dict):
        raise _payload_error("tool entry must be an object", path)
    _expect_keys(
        raw,
        {
            "name",
            "qualname",
            "kind",
            "resolution",
            "description",
            "is_async",
            "parameters",
            "output_schema",
            "diagnostics",
        },
        set(),
        path,
    )
    for key in ("name", "qualname", "kind", "description"):
        if not isinstance(raw[key], str):
            raise _payload_error(f"{key!r} must be a string", [*path, key])
    if not raw["name"] or not raw["qualname"] or not raw["kind"]:
        raise _payload_error("tool name/qualname/kind must be non-empty", path)
    resolution = raw["resolution"]
    if resolution not in _VALID_RESOLUTIONS:
        raise _payload_error(
            f"resolution must be one of {sorted(_VALID_RESOLUTIONS)}",
            [*path, "resolution"],
        )
    if not isinstance(raw["is_async"], bool):
        raise _payload_error("'is_async' must be a boolean", [*path, "is_async"])
    parameters = _require_json_mapping(
        raw["parameters"], [*path, "parameters"], "parameters"
    )
    if parameters.get("type") != "object" or not isinstance(
        parameters.get("properties"), Mapping
    ):
        raise _payload_error(
            "parameters must be a JSON Schema object with properties",
            [*path, "parameters"],
        )
    output_schema = raw["output_schema"]
    if output_schema is not None:
        output_schema = _require_json_mapping(
            output_schema, [*path, "output_schema"], "output_schema"
        )
    diagnostics = _parse_diagnostics(raw["diagnostics"], [*path, "diagnostics"])
    return DiscoveredTool(
        name=raw["name"],
        qualname=raw["qualname"],
        kind=raw["kind"],
        resolution=resolution,
        description=raw["description"],
        is_async=raw["is_async"],
        parameters=parameters,
        output_schema=output_schema,
        diagnostics=diagnostics,
    )


def _parse_distributions(raw: Any) -> tuple[DistributionInfo, ...]:
    if not isinstance(raw, list):
        raise _payload_error("'distributions' must be a list", ["distributions"])
    entries: list[DistributionInfo] = []
    for index, item in enumerate(raw):
        path = ["distributions", str(index)]
        if not isinstance(item, dict):
            raise _payload_error("distribution entry must be an object", path)
        entry = cast(dict[str, Any], item)
        _expect_keys(entry, {"name", "version"}, set(), path)
        if not _non_empty_string(entry["name"]) or not isinstance(
            entry["version"], str
        ):
            raise _payload_error("distribution name/version must be strings", path)
        entries.append(DistributionInfo(name=entry["name"], version=entry["version"]))
    return tuple(entries)


def parse_discovery_payload(payload: Any) -> DiscoveryResult:
    """Validate a target discovery payload and return a typed result.

    Raises:
        DiscoveryError: With code ``invalid_discovery_payload`` when the
            mapping is malformed.
    """
    if not isinstance(payload, dict):
        raise _payload_error("discovery payload must be an object")
    _expect_keys(
        payload,
        {
            "schema_version",
            "module",
            "module_file",
            "qualname",
            "distributions",
            "tools",
            "diagnostics",
        },
        set(),
        [],
    )
    version = payload["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise _payload_error(
            f"unsupported discovery schema_version {version!r}; "
            f"expected {SCHEMA_VERSION}",
            ["schema_version"],
        )
    module = payload["module"]
    if not _non_empty_string(module):
        raise _payload_error("'module' must be a non-empty string", ["module"])
    module_file = payload["module_file"]
    if module_file is not None and not isinstance(module_file, str):
        raise _payload_error("'module_file' must be a string or null", ["module_file"])
    qualname = payload["qualname"]
    if qualname is not None and not isinstance(qualname, str):
        raise _payload_error("'qualname' must be a string or null", ["qualname"])
    distributions = _parse_distributions(payload["distributions"])
    raw_tools = payload["tools"]
    if not isinstance(raw_tools, list):
        raise _payload_error("'tools' must be a list", ["tools"])
    tools = [_parse_tool(raw, index) for index, raw in enumerate(raw_tools)]
    diagnostics = _parse_diagnostics(payload["diagnostics"], ["diagnostics"])
    return DiscoveryResult(
        module=module,
        module_file=module_file,
        qualname=qualname,
        distributions=distributions,
        tools=tuple(tools),
        diagnostics=diagnostics,
        schema_version=version,
    )


def discover(
    client: Any,
    module: str,
    *,
    qualname: str | None = None,
    selection: Sequence[str] | None = None,
) -> DiscoveryResult:
    """Request target-environment discovery through *client*.

    Args:
        client: Worker boundary object exposing ``discover(payload) -> dict``.
        module: Dotted target module name.
        qualname: Optional dotted attribute path relative to *module*.
        selection: Optional explicit list of callable names.

    Returns:
        The validated discovery result, including any error diagnostics.

    Raises:
        DiscoveryError: If the request inputs are malformed or the worker
            returns a malformed payload.
    """
    request = build_discovery_payload(module, qualname=qualname, selection=selection)
    discover_fn = getattr(client, "discover", None)
    if not callable(discover_fn):
        raise DiscoveryError(
            "client does not expose discover(payload)",
            code="invalid_discovery_client",
        )
    payload = discover_fn(request)
    return parse_discovery_payload(payload)


def _raise_for_module_errors(
    result: DiscoveryResult,
    diagnostics: Sequence[DiscoveryDiagnostic],
) -> None:
    first = diagnostics[0]
    more = ""
    if len(diagnostics) > 1:
        more = f" (+{len(diagnostics) - 1} more diagnostic(s))"
    raise DiscoveryError(
        first.message + more,
        code=first.code,
        path=first.path,
        diagnostics=diagnostics,
    )


def _unsupported_tool_error(tool: DiscoveredTool, path: list[str]) -> DiscoveryError:
    errors = tool.errors
    detail = "; ".join(f"{d.code}: {d.message}" for d in errors)
    return DiscoveryError(
        f"callable {tool.name!r} has unsupported parts: {detail}",
        code="unsupported_callable",
        path=path,
        diagnostics=errors,
    )


def select_tools(
    result: DiscoveryResult | Mapping[str, Any],
    selected: Sequence[str] | None = None,
) -> tuple[DiscoveredTool, ...]:
    """Select validated, supported callables for registration.

    Args:
        result: Validated discovery result or raw payload mapping.
        selected: Explicit callable names relative to the inspected target.
            ``None`` selects every discovered tool; every selected tool must
            still be supported.

    Returns:
        Selected tools in the requested order (or discovery order for
        ``None``).

    Raises:
        DiscoveryError: For module-level diagnostics, unknown or duplicate
            selections, unsupported selected callables, or an empty result.
    """
    parsed = (
        result
        if isinstance(result, DiscoveryResult)
        else parse_discovery_payload(result)
    )
    if parsed.errors:
        _raise_for_module_errors(parsed, parsed.errors)
    if not parsed.tools:
        raise DiscoveryError(
            f"no callables discovered in {parsed.module!r}",
            code="empty_selection",
            path=["selection"],
        )

    if selected is None:
        unsupported = [tool for tool in parsed.tools if not tool.supported]
        if unsupported:
            first = unsupported[0]
            path = ["selection", first.name]
            raise _unsupported_tool_error(first, path)
        return parsed.tools

    if isinstance(selected, (str, bytes)) or not isinstance(selected, Sequence):
        raise DiscoveryError(
            "'selected' must be a sequence of callable names",
            code="invalid_selection",
            path=["selection"],
        )
    names: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(selected):
        if not _non_empty_string(item):
            raise DiscoveryError(
                "selection entries must be non-empty strings",
                code="invalid_selection",
                path=["selection", str(index)],
            )
        if item in seen:
            raise DiscoveryError(
                f"duplicate selection entry {item!r}",
                code="duplicate_selection",
                path=["selection", item],
            )
        seen.add(item)
        names.append(item)
    if not names:
        raise DiscoveryError(
            f"no callables selected from {parsed.module!r}",
            code="empty_selection",
            path=["selection"],
        )
    available = {tool.name for tool in parsed.tools}
    chosen: list[DiscoveredTool] = []
    for name in names:
        tool = parsed.tool(name)
        if tool is None:
            listing = ", ".join(sorted(available)) or "(none)"
            raise DiscoveryError(
                f"callable {name!r} is not offered by {parsed.module!r}; "
                f"available: {listing}",
                code="unknown_selection",
                path=["selection", name],
            )
        if not tool.supported:
            raise _unsupported_tool_error(tool, ["selection", name])
        chosen.append(tool)
    return tuple(chosen)

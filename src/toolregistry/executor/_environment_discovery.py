"""Target-interpreter discovery for environment-bound tools.

This module is loaded by the environment worker bootstrap by absolute path,
so it must stay entirely standard-library based: the selected target
interpreter is launched with ``-I`` and has no ToolRegistry SDK installed.

``discover(payload)`` inspects a module (or one of its attributes) in the
target interpreter and returns a JSON-serializable description of the
callables it offers, together with the parameter schema and structured
diagnostics for unsupported arguments, annotations and defaults.  It never
executes the discovered callables and never instantiates classes.

Payload keys:

``module``
    Required dotted module name.
``qualname``
    Optional dotted attribute path relative to ``module`` (for example
    ``"Tools"`` or ``"Tools.run"``).
``selection``
    Optional list of callable names relative to the selected target.  When
    present, only the named callables are inspected and returned; unknown
    names produce an error diagnostic.  When omitted, every public callable
    offered by the target is inspected.

Returned mapping keys are documented in :func:`discover`.  Diagnostics use
``{"code", "message", "path", "severity"}`` where ``path`` is a list of
segments locating the problem (``["parameters", "x"]`` for arguments) and
``severity`` is ``"error"`` or ``"warning"``.  Any error-level diagnostic is
intended to block registration of that callable; warnings are informational.
"""

from __future__ import annotations

import collections.abc as _abc
import dataclasses
import enum
import importlib
import importlib.metadata
import inspect
import types
import typing
from typing import Any

SCHEMA_VERSION = 1

_ERROR = "error"
_WARNING = "warning"

#: Exact JSON-native primitive annotations and their schema spelling.
_PRIMITIVE_TYPES: dict[Any, str] = {
    bool: "boolean",
    int: "integer",
    float: "number",
    str: "string",
    type(None): "null",
}

_JSON_SCALAR_EXACT_TYPES = (type(None), bool, int, float, str)

_MAPPING_ORIGINS = (dict, _abc.Mapping, _abc.MutableMapping)
_SEQUENCE_ORIGINS = (list, _abc.Sequence, _abc.MutableSequence)

_MAX_MESSAGE = 4000


class _SchemaError(Exception):
    """Internal conversion failure carrying a diagnostic path."""

    def __init__(self, message: str, path: list[str]) -> None:
        super().__init__(message)
        self.message = message
        self.path = list(path)


def _diag(
    code: str,
    message: str,
    path: list[str] | None = None,
    *,
    severity: str = _ERROR,
) -> dict[str, Any]:
    text = (
        message if len(message) <= _MAX_MESSAGE else message[: _MAX_MESSAGE - 3] + "..."
    )
    return {
        "code": code,
        "message": text,
        "path": [str(part) for part in (path or [])],
        "severity": severity,
    }


def _error_text(exc: BaseException) -> str:
    detail = str(exc)
    name = type(exc).__name__
    return f"{name}: {detail}" if detail else name


def _module_file(module: Any) -> str | None:
    path = getattr(module, "__file__", None)
    if isinstance(path, str) and path:
        return path
    spec = getattr(module, "__spec__", None)
    origin = getattr(spec, "origin", None)
    if isinstance(origin, str) and origin not in ("built-in", "frozen"):
        return origin
    return None


def _distributions_for(module_name: str) -> list[dict[str, str]]:
    """Return standard distribution inventory entries providing *module_name*."""
    top = module_name.split(".", 1)[0]
    try:
        mapping = importlib.metadata.packages_distributions()
    except Exception:
        return []
    names = sorted(set(mapping.get(top, ()) or ()))
    entries: list[dict[str, str]] = []
    for name in names:
        try:
            version = importlib.metadata.version(name)
        except Exception:
            version = ""
        entries.append({"name": name, "version": version})
    return entries


# ---------------------------------------------------------------------------
# JSON boundary validation for defaults and Literal values
# ---------------------------------------------------------------------------


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (not isinstance(value, float) or value == value)
        and value not in (float("inf"), float("-inf"))
    )


def _exact_json_scalar(value: Any) -> bool:
    if type(value) is float:
        return value == value and value not in (float("inf"), float("-inf"))
    return type(value) in _JSON_SCALAR_EXACT_TYPES


def _json_default(value: Any, path: list[str], stack: set[int]) -> Any:
    """Convert a Python default to a JSON boundary value or raise."""
    if _exact_json_scalar(value):
        return value
    if type(value) is list:
        marker = id(value)
        if marker in stack:
            raise _SchemaError("default value contains a cyclic list", path)
        stack.add(marker)
        try:
            return [_json_default(item, path, stack) for item in value]
        finally:
            stack.discard(marker)
    if type(value) is dict:
        marker = id(value)
        if marker in stack:
            raise _SchemaError("default value contains a cyclic mapping", path)
        stack.add(marker)
        try:
            result: dict[str, Any] = {}
            for key, item in value.items():
                if type(key) is not str:
                    raise _SchemaError(
                        "default mapping keys must be strings; "
                        f"got {type(key).__name__}",
                        path,
                    )
                result[key] = _json_default(item, path, stack)
            return result
        finally:
            stack.discard(marker)
    raise _SchemaError(
        f"default value of type {type(value).__name__!r} is not a JSON value",
        path,
    )


# ---------------------------------------------------------------------------
# Annotation -> JSON Schema (JSON-native types only, no semantic adapters)
# ---------------------------------------------------------------------------


def _is_typeddict(annotation: Any) -> bool:
    checker = getattr(typing, "is_typeddict", None)
    if checker is not None:
        try:
            if checker(annotation):
                return True
        except Exception:
            pass
    return (
        inspect.isclass(annotation)
        and hasattr(annotation, "__required_keys__")
        and hasattr(annotation, "__annotations__")
        and hasattr(annotation, "__total__")
    )


def _unwrap_qualifier(annotation: Any) -> tuple[str | None, Any]:
    origin = typing.get_origin(annotation)
    if origin is not None:
        name = getattr(origin, "_name", None) or getattr(origin, "__name__", "")
        if name in ("Required", "NotRequired", "ReadOnly"):
            args = typing.get_args(annotation)
            if args:
                return str(name), args[0]
    name = getattr(annotation, "_name", None)
    if name in ("Required", "NotRequired", "ReadOnly"):
        return str(name), annotation
    return None, annotation


def _metadata_items(annotation: Any) -> list[Any]:
    """Return Annotated metadata items."""
    origin = typing.get_origin(annotation)
    if origin is not typing.Annotated:
        return []
    return list(typing.get_args(annotation)[1:])


def _apply_annotated(schema: dict[str, Any], items: list[Any]) -> dict[str, Any]:
    result = dict(schema)
    for item in items:
        _apply_one_metadata(result, item, set())
    return result


def _apply_one_metadata(target: dict[str, Any], item: Any, seen: set[int]) -> None:
    marker = id(item)
    if marker in seen:
        return
    seen.add(marker)
    description = getattr(item, "description", None)
    if isinstance(description, str) and description:
        target["description"] = description
    constraint_map = (
        ("ge", "minimum"),
        ("gt", "exclusiveMinimum"),
        ("le", "maximum"),
        ("lt", "exclusiveMaximum"),
        ("max_length", "maxLength"),
        ("min_length", "minLength"),
    )
    for attr, keyword in constraint_map:
        value = getattr(item, attr, None)
        if _is_finite_number(value):
            target[keyword] = value
    nested = getattr(item, "metadata", None)
    if isinstance(nested, (list, tuple)):
        for sub in nested:
            _apply_one_metadata(target, sub, seen)


def _literal_schema(values: tuple[Any, ...], path: list[str]) -> dict[str, Any]:
    normalized: list[Any] = []
    for index, value in enumerate(values):
        if not _exact_json_scalar(value):
            raise _SchemaError(
                f"Literal value {value!r} is not a JSON scalar",
                [*path, "enum", str(index)],
            )
        normalized.append(value)
    schema: dict[str, Any] = {"enum": normalized}
    type_names = {_PRIMITIVE_TYPES.get(type(value)) for value in normalized}
    if len(type_names) == 1:
        only = next(iter(type_names))
        if only is not None:
            schema["type"] = only
    return schema


def _typeddict_schema(
    annotation: Any, path: list[str], stack: set[int]
) -> dict[str, Any]:
    marker = id(annotation)
    if marker in stack:
        name = getattr(annotation, "__name__", repr(annotation))
        raise _SchemaError(f"recursive annotation {name!r} is not supported", path)
    try:
        hints = typing.get_type_hints(annotation, include_extras=True)
    except Exception as exc:
        name = getattr(annotation, "__name__", repr(annotation))
        raise _SchemaError(
            f"could not resolve TypedDict {name!r}: {_error_text(exc)}", path
        ) from exc
    required_keys = getattr(annotation, "__required_keys__", None)
    if required_keys is None:
        total = bool(getattr(annotation, "__total__", True))
        required_set = set(hints) if total else set()
    else:
        required_set = set(required_keys)
    stack.add(marker)
    try:
        properties: dict[str, Any] = {}
        required: list[str] = []
        for name, field_annotation in hints.items():
            qualifier, base = _unwrap_qualifier(field_annotation)
            if qualifier == "Required":
                required_set.add(name)
            elif qualifier == "NotRequired":
                required_set.discard(name)
            properties[name] = annotation_schema(
                base, [*path, "properties", name], stack
            )
            if name in required_set:
                required.append(name)
        result: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            result["required"] = required
        return result
    finally:
        stack.discard(marker)


def _mapping_schema(
    args: tuple[Any, ...], path: list[str], stack: set[int]
) -> dict[str, Any]:
    if not args:
        return {"type": "object"}
    if len(args) != 2:
        raise _SchemaError(
            f"unsupported mapping annotation with {len(args)} arguments", path
        )
    key_annotation, value_annotation = args
    if key_annotation is not str and key_annotation is not Any:
        raise _SchemaError(
            "mapping key annotation must be str (JSON object keys are strings; "
            f"no coercion is applied for {key_annotation!r})",
            [*path, "additionalProperties"],
        )
    value_schema = annotation_schema(
        value_annotation, [*path, "additionalProperties"], stack
    )
    return {"type": "object", "additionalProperties": value_schema}


def _sequence_schema(
    args: tuple[Any, ...], path: list[str], stack: set[int]
) -> dict[str, Any]:
    if not args:
        return {"type": "array"}
    if len(args) != 1:
        raise _SchemaError(
            f"unsupported sequence annotation with {len(args)} arguments", path
        )
    item_schema = annotation_schema(args[0], [*path, "items"], stack)
    return {"type": "array", "items": item_schema}


def _union_schema(
    args: tuple[Any, ...], path: list[str], stack: set[int]
) -> dict[str, Any]:
    branches: list[dict[str, Any]] = []
    for index, branch_type in enumerate(args):
        branches.append(
            annotation_schema(branch_type, [*path, "anyOf", str(index)], stack)
        )
    return {"anyOf": branches}


def _class_annotation_error(annotation: type, path: list[str]) -> _SchemaError:
    name = getattr(annotation, "__name__", repr(annotation))
    if inspect.isclass(annotation) and issubclass(annotation, enum.Enum):
        return _SchemaError(
            f"Enum annotation {name!r} requires conversion to a Python Enum; "
            "no implicit adapter is generated",
            path,
        )
    if dataclasses.is_dataclass(annotation):
        return _SchemaError(
            f"dataclass annotation {name!r} requires record conversion; "
            "no implicit adapter is generated",
            path,
        )
    return _SchemaError(
        f"class annotation {name!r} is not JSON-native; "
        "no implicit adapter is generated",
        path,
    )


def _unwrap_alias(
    annotation: Any, path: list[str], stack: set[int]
) -> tuple[Any, bool, int | None]:
    """Unwrap NewType / PEP 695 alias / Final.

    Returns ``(annotation, changed, marker)`` where *marker* is a stack entry
    that the caller must discard after converting the unwrapped value.
    """
    if hasattr(annotation, "__supertype__") and not inspect.isclass(annotation):
        return annotation.__supertype__, True, None
    final_type = getattr(typing, "Final", None)
    if final_type is not None and typing.get_origin(annotation) is final_type:
        args = typing.get_args(annotation)
        return (args[0] if args else Any), True, None
    if type(annotation).__name__ == "TypeAliasType" and hasattr(
        annotation, "__value__"
    ):
        marker = id(annotation)
        if marker in stack:
            name = getattr(annotation, "__name__", repr(annotation))
            raise _SchemaError(f"recursive type alias {name!r} is not supported", path)
        stack.add(marker)
        return annotation.__value__, True, marker
    return annotation, False, None


def _is_plain_primitive(annotation: Any) -> bool:
    for known in _PRIMITIVE_TYPES:
        if annotation is known:
            return True
    return False


def _special_annotation_schema(
    annotation: Any, path: list[str]
) -> dict[str, Any] | None:
    if annotation is Any or annotation is object:
        return {}
    if annotation is None or annotation is type(None):
        return {"type": "null"}
    if _is_plain_primitive(annotation):
        return {"type": _PRIMITIVE_TYPES[annotation]}
    if annotation is typing.NoReturn or getattr(annotation, "_name", "") == "Never":
        raise _SchemaError("annotation 'Never' cannot describe a value", path)
    return None


def _origin_annotation_schema(
    annotation: Any,
    origin: Any,
    args: tuple[Any, ...],
    path: list[str],
    stack: set[int],
) -> dict[str, Any] | None:
    if origin is typing.Annotated:
        base = args[0] if args else Any
        base_schema = annotation_schema(base, path, stack)
        return _apply_annotated(base_schema, _metadata_items(annotation))
    if origin is typing.Literal:
        return _literal_schema(args, path)
    if origin in (typing.Union, types.UnionType):
        return _union_schema(args, path, stack)
    if origin in _MAPPING_ORIGINS:
        return _mapping_schema(args, path, stack)
    if origin in _SEQUENCE_ORIGINS:
        return _sequence_schema(args, path, stack)
    if origin in (tuple, set, frozenset, _abc.Set, _abc.MutableSet):
        raise _SchemaError(
            f"annotation {annotation!r} requires a Python container type; "
            "JSON arrays decode to list and no implicit adapter is generated",
            path,
        )
    return None


def _bare_annotation_schema(annotation: Any) -> dict[str, Any] | None:
    if annotation is list or annotation is _abc.Sequence:
        return {"type": "array"}
    if annotation is _abc.MutableSequence:
        return {"type": "array"}
    if annotation is dict or annotation is _abc.Mapping:
        return {"type": "object"}
    if annotation is _abc.MutableMapping:
        return {"type": "object"}
    return None


def annotation_schema(
    annotation: Any,
    path: list[str],
    stack: set[int],
) -> dict[str, Any]:
    """Convert a resolved annotation to JSON Schema or raise ``_SchemaError``."""
    unwrapped, changed, marker = _unwrap_alias(annotation, path, stack)
    if changed:
        try:
            return annotation_schema(unwrapped, path, stack)
        finally:
            if marker is not None:
                stack.discard(marker)

    special = _special_annotation_schema(annotation, path)
    if special is not None:
        return special

    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    origin_schema = _origin_annotation_schema(annotation, origin, args, path, stack)
    if origin_schema is not None:
        return origin_schema

    bare = _bare_annotation_schema(annotation)
    if bare is not None:
        return bare

    if _is_typeddict(annotation):
        return _typeddict_schema(annotation, path, stack)

    if inspect.isclass(annotation):
        if issubclass(annotation, _abc.Callable):
            raise _SchemaError(
                f"callable annotation {annotation!r} is not JSON-native", path
            )
        raise _class_annotation_error(annotation, path)

    raise _SchemaError(f"unsupported annotation {annotation!r}", path)


# ---------------------------------------------------------------------------
# Signature inspection
# ---------------------------------------------------------------------------


def _resolve_hints(
    func: Any, localns: dict[str, Any] | None
) -> tuple[dict[str, Any], BaseException | None]:
    globalns = getattr(func, "__globals__", None)
    if not isinstance(globalns, dict):
        globalns = {}
    try:
        hints = typing.get_type_hints(
            func, globalns=globalns, localns=localns, include_extras=True
        )
        return hints, None
    except Exception as exc:
        return {}, exc


def _resolve_one_annotation(raw: str, func: Any, localns: dict[str, Any] | None) -> Any:
    globalns = getattr(func, "__globals__", None)
    if not isinstance(globalns, dict):
        globalns = {}

    def dummy(a: Any) -> None:  # pragma: no cover - template only
        return None

    dummy.__annotations__ = {"a": raw}
    hints = typing.get_type_hints(
        dummy, globalns=globalns, localns=localns, include_extras=True
    )
    return hints["a"]


def _resolve_parameter_annotation(
    name: str,
    raw: Any,
    hints: dict[str, Any],
    hint_error: BaseException | None,
    func: Any,
    localns: dict[str, Any] | None,
) -> tuple[Any, BaseException | None]:
    if raw is inspect.Parameter.empty:
        return inspect.Parameter.empty, None
    if not isinstance(raw, str):
        return raw, None
    if name in hints:
        return hints[name], None
    try:
        return _resolve_one_annotation(raw, func, localns), None
    except Exception as exc:
        return raw, exc if hint_error is None else hint_error


def _parameter_kind_diagnostic(
    name: str, kind: inspect._ParameterKind, prop_path: list[str]
) -> dict[str, Any] | None:
    if kind is inspect.Parameter.POSITIONAL_ONLY:
        return _diag(
            "unsupported_parameter_kind",
            f"parameter {name!r} is positional-only and cannot be supplied by keyword",
            prop_path,
        )
    if kind is inspect.Parameter.VAR_POSITIONAL:
        return _diag(
            "unsupported_parameter_kind",
            f"variadic parameter '*{name}' cannot be represented in JSON Schema",
            prop_path,
        )
    if kind is inspect.Parameter.VAR_KEYWORD:
        return _diag(
            "unsupported_parameter_kind",
            f"variadic parameter '**{name}' cannot be represented in JSON Schema",
            prop_path,
        )
    return None


def _parameter_diagnostics(
    name: str,
    kind: inspect._ParameterKind,
    prop_path: list[str],
    annotation: Any,
    annotation_error: BaseException | None,
) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    kind_diag = _parameter_kind_diagnostic(name, kind, prop_path)
    if kind_diag is not None:
        diagnostics.append(kind_diag)
    if annotation is inspect.Parameter.empty:
        diagnostics.append(
            _diag(
                "missing_annotation",
                f"parameter {name!r} has no type annotation; its schema accepts "
                "any JSON value",
                prop_path,
                severity=_WARNING,
            )
        )
    elif annotation_error is not None:
        diagnostics.append(
            _diag(
                "unresolved_annotation",
                f"could not resolve annotation for parameter {name!r}: "
                f"{_error_text(annotation_error)}",
                prop_path,
            )
        )
    return diagnostics


_UNSUPPORTED_KINDS = (
    inspect.Parameter.POSITIONAL_ONLY,
    inspect.Parameter.VAR_POSITIONAL,
    inspect.Parameter.VAR_KEYWORD,
)


def _parameter_schema(
    name: str,
    param: inspect.Parameter,
    annotation: Any,
    annotation_error: BaseException | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    prop_path = ["parameters", name]
    diagnostics = _parameter_diagnostics(
        name, param.kind, prop_path, annotation, annotation_error
    )
    if param.kind in _UNSUPPORTED_KINDS:
        return {}, diagnostics

    if annotation is inspect.Parameter.empty or annotation_error is not None:
        prop: dict[str, Any] = {}
    else:
        try:
            prop = annotation_schema(annotation, prop_path, set())
        except _SchemaError as exc:
            diagnostics.append(_diag("unsupported_annotation", exc.message, exc.path))
            prop = {}

    if param.default is not inspect.Parameter.empty:
        try:
            prop["default"] = _json_default(param.default, prop_path, set())
        except _SchemaError as exc:
            diagnostics.append(_diag("unsupported_default", exc.message, exc.path))
    return prop, diagnostics


def _special_parameters(
    signature: inspect.Signature, skip_first: bool
) -> list[inspect.Parameter]:
    params = list(signature.parameters.values())
    if skip_first and params:
        first = params[0]
        if first.name in ("self", "cls"):
            params = params[1:]
    return params


def _return_annotation(
    hints: dict[str, Any],
    hint_error: BaseException | None,
    annotations_fn: Any,
    localns: dict[str, Any] | None,
) -> tuple[Any, BaseException | None]:
    annotations = getattr(annotations_fn, "__annotations__", None)
    raw = None
    if "return" in hints:
        raw = hints["return"]
    elif isinstance(annotations, dict):
        raw = annotations.get("return")
    if raw is None or raw is inspect.Parameter.empty:
        return None, None
    if not isinstance(raw, str):
        return raw, None
    try:
        return _resolve_one_annotation(raw, annotations_fn, localns), None
    except Exception as exc:
        return raw, hint_error if hint_error is not None else exc


def _return_schema(
    hints: dict[str, Any],
    hint_error: BaseException | None,
    annotations_fn: Any,
    localns: dict[str, Any] | None,
    diagnostics: list[dict[str, Any]],
) -> dict[str, Any] | None:
    raw, resolve_error = _return_annotation(hints, hint_error, annotations_fn, localns)
    if raw is None:
        return None
    if resolve_error is not None:
        diagnostics.append(
            _diag(
                "unsupported_return_annotation",
                f"could not resolve return annotation: {_error_text(resolve_error)}",
                ["return"],
                severity=_WARNING,
            )
        )
        return None
    if raw is None or raw is type(None) or raw is Any or raw is object:
        return None
    try:
        schema = annotation_schema(raw, ["return"], set())
    except _SchemaError as exc:
        diagnostics.append(
            _diag(
                "unsupported_return_annotation",
                exc.message,
                ["return"],
                severity=_WARNING,
            )
        )
        return None
    return schema or None


def _callable_is_async(callable_obj: Any, annotations_fn: Any) -> bool:
    for candidate in (callable_obj, annotations_fn):
        if candidate is not None and inspect.iscoroutinefunction(candidate):
            return True
    call = getattr(callable_obj, "__call__", None)  # noqa: B004
    return bool(call is not None and inspect.iscoroutinefunction(call))


def _describe_callable(candidate: dict[str, Any]) -> dict[str, Any]:
    """Inspect one candidate and return its JSON tool descriptor."""
    diagnostics: list[dict[str, Any]] = []
    unsupported = candidate.get("unsupported")
    base: dict[str, Any] = {
        "name": candidate["name"],
        "qualname": candidate["qualname"],
        "resolution": candidate["resolution"],
        "kind": candidate["kind"],
        "description": candidate["description"],
        "is_async": False,
        "parameters": {"type": "object", "properties": {}},
        "output_schema": None,
        "diagnostics": diagnostics,
    }
    if unsupported:
        diagnostics.append(_diag("unsupported_callable", unsupported, ["callable"]))
        return base

    callable_obj = candidate["callable_obj"]
    annotations_fn = candidate["annotations_fn"]
    localns = candidate["localns"]
    skip_first = candidate["skip_first"]

    try:
        signature = inspect.signature(callable_obj)
    except (TypeError, ValueError) as exc:
        diagnostics.append(
            _diag(
                "unsupported_signature",
                f"cannot inspect signature: {_error_text(exc)}",
                ["callable"],
            )
        )
        base["is_async"] = _callable_is_async(callable_obj, annotations_fn)
        return base

    base["is_async"] = _callable_is_async(callable_obj, annotations_fn)
    hints, hint_error = _resolve_hints(annotations_fn, localns)

    properties: dict[str, Any] = {}
    required: list[str] = []
    for param in _special_parameters(signature, skip_first):
        if param.name == "_ctx":
            # V1 injects the worker ExecutionContext for a declared ``_ctx``;
            # it is not part of the callable's JSON schema.
            continue
        annotation, annotation_error = _resolve_parameter_annotation(
            param.name,
            param.annotation,
            hints,
            hint_error,
            annotations_fn,
            localns,
        )
        prop, param_diags = _parameter_schema(
            param.name, param, annotation, annotation_error
        )
        diagnostics.extend(param_diags)
        variadic = param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        )
        if variadic:
            continue
        properties[param.name] = prop
        if param.default is inspect.Parameter.empty:
            required.append(param.name)

    parameters: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        parameters["required"] = required
    base["parameters"] = parameters
    base["output_schema"] = _return_schema(
        hints, hint_error, annotations_fn, localns, diagnostics
    )
    return base


# ---------------------------------------------------------------------------
# Target resolution and candidate collection
# ---------------------------------------------------------------------------


def _description_for(obj: Any, fallback: Any = None) -> str:
    doc = getattr(fallback if fallback is not None else obj, "__doc__", None)
    if not isinstance(doc, str) or not doc:
        doc = getattr(obj, "__doc__", None)
    return doc if isinstance(doc, str) else ""


def _function_candidate(
    *,
    name: str,
    qualname: str,
    kind: str,
    resolution: str,
    callable_obj: Any,
    annotations_fn: Any,
    description_obj: Any,
    localns: dict[str, Any] | None = None,
    skip_first: bool = False,
    unsupported: str | None = None,
) -> dict[str, Any]:
    return {
        "name": name,
        "qualname": qualname,
        "kind": kind,
        "resolution": resolution,
        "callable_obj": callable_obj,
        "annotations_fn": annotations_fn,
        "description": _description_for(callable_obj, description_obj),
        "localns": localns,
        "skip_first": skip_first,
        "unsupported": unsupported,
    }


def _class_constructibility(cls: type) -> str | None:
    try:
        signature = inspect.signature(cls)
    except (TypeError, ValueError) as exc:
        return (
            f"class {cls.__name__!r} constructor signature cannot be inspected: "
            f"{_error_text(exc)}"
        )
    for param in signature.parameters.values():
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        if param.default is inspect.Parameter.empty:
            return (
                f"class {cls.__name__!r} requires constructor argument "
                f"{param.name!r}; instance methods cannot be invoked without "
                "an explicit instance"
            )
    return None


def _class_descriptors(cls: type) -> dict[str, Any]:
    collected: dict[str, Any] = {}
    for klass in reversed(inspect.getmro(cls)):
        if klass is object:
            continue
        for name, raw in klass.__dict__.items():
            if name.startswith("_"):
                continue
            if isinstance(raw, (staticmethod, classmethod)) or inspect.isfunction(raw):
                collected[name] = raw
    return collected


def _class_candidates(cls: type, prefix: str) -> list[dict[str, Any]]:
    localns = {cls.__name__: cls, **dict(vars(cls))}
    instance_error = _class_constructibility(cls)
    collected = _class_descriptors(cls)
    candidates: list[dict[str, Any]] = []
    for name in sorted(collected):
        raw = collected[name]
        call_qualname = f"{prefix}.{name}" if prefix else name
        if isinstance(raw, staticmethod):
            func = raw.__func__
            candidates.append(
                _function_candidate(
                    name=name,
                    qualname=call_qualname,
                    kind="staticmethod",
                    resolution="attribute",
                    callable_obj=getattr(cls, name),
                    annotations_fn=func,
                    description_obj=func,
                    localns=localns,
                )
            )
        elif isinstance(raw, classmethod):
            func = raw.__func__
            candidates.append(
                _function_candidate(
                    name=name,
                    qualname=call_qualname,
                    kind="classmethod",
                    resolution="attribute",
                    callable_obj=getattr(cls, name),
                    annotations_fn=func,
                    description_obj=func,
                    localns=localns,
                )
            )
        else:
            candidates.append(
                _function_candidate(
                    name=name,
                    qualname=call_qualname,
                    kind="method",
                    resolution="instance_method",
                    callable_obj=raw,
                    annotations_fn=raw,
                    description_obj=raw,
                    localns=localns,
                    skip_first=True,
                    unsupported=instance_error,
                )
            )
    return candidates


def _object_method_candidates(obj: Any, prefix: str) -> list[dict[str, Any]]:
    collected = _class_descriptors(type(obj))
    candidates: list[dict[str, Any]] = []
    for name in sorted(collected):
        attr = getattr(obj, name)
        if not callable(attr):
            continue
        raw = collected[name]
        annotations_fn = getattr(attr, "__func__", attr)
        kind = (
            "staticmethod"
            if isinstance(raw, staticmethod)
            else "classmethod"
            if isinstance(raw, classmethod)
            else "method"
        )
        candidates.append(
            _function_candidate(
                name=name,
                qualname=f"{prefix}.{name}" if prefix else name,
                kind=kind,
                resolution="attribute",
                callable_obj=attr,
                annotations_fn=annotations_fn,
                description_obj=annotations_fn,
            )
        )
    return candidates


def _module_candidates(module: Any) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for name, func in sorted(inspect.getmembers(module, inspect.isfunction)):
        if name.startswith("_"):
            continue
        if getattr(func, "__module__", None) != module.__name__:
            continue
        candidates.append(
            _function_candidate(
                name=name,
                qualname=name,
                kind="function",
                resolution="attribute",
                callable_obj=func,
                annotations_fn=func,
                description_obj=func,
            )
        )
    return candidates


def _single_callable_candidate(
    target: Any, qualname: str, relative_name: str
) -> list[dict[str, Any]]:
    if inspect.isfunction(target):
        kind = "function"
        annotations_fn = target
    elif inspect.ismethod(target):
        kind = "method"
        annotations_fn = getattr(target, "__func__", target)
    elif inspect.isbuiltin(target) or inspect.ismethoddescriptor(target):
        kind = "function"
        annotations_fn = target
    elif callable(target):
        kind = "callable"
        call = getattr(target, "__call__", target)
        annotations_fn = getattr(call, "__func__", call)
    else:
        return _object_method_candidates(target, qualname)
    return [
        _function_candidate(
            name=relative_name,
            qualname=qualname,
            kind=kind,
            resolution="attribute",
            callable_obj=target,
            annotations_fn=annotations_fn,
            description_obj=annotations_fn,
        )
    ]


def _resolve_from_module(module: Any, path: str) -> Any:
    obj = module
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj


def _explicit_instance_method(module: Any, qualname: str) -> dict[str, Any] | None:
    if "." not in qualname:
        return None
    parent_path, attr_name = qualname.rsplit(".", 1)
    try:
        parent = _resolve_from_module(module, parent_path)
    except AttributeError:
        return None
    if not inspect.isclass(parent):
        return None
    try:
        raw = inspect.getattr_static(parent, attr_name)
    except AttributeError:
        return None
    if not inspect.isfunction(raw):
        return None
    localns = {parent.__name__: parent, **dict(vars(parent))}
    return _function_candidate(
        name=attr_name,
        qualname=qualname,
        kind="method",
        resolution="instance_method",
        callable_obj=raw,
        annotations_fn=raw,
        description_obj=raw,
        localns=localns,
        skip_first=True,
        unsupported=_class_constructibility(parent),
    )


def _target_candidates(
    module: Any, qualname: str | None, target: Any
) -> list[dict[str, Any]]:
    if qualname is None:
        return _module_candidates(module)
    if inspect.isclass(target):
        return _class_candidates(target, qualname)
    relative_name = qualname.rsplit(".", 1)[-1]
    explicit = _explicit_instance_method(module, qualname)
    if explicit is not None:
        return [explicit]
    return _single_callable_candidate(target, qualname, relative_name)


def _validate_payload(payload: Any) -> tuple[str, str | None, list[str] | None]:
    if not isinstance(payload, dict):
        raise _SchemaError("discover payload must be a JSON object", [])
    module_name = payload.get("module")
    if not isinstance(module_name, str) or not module_name.strip():
        raise _SchemaError("'module' must be a non-empty string", ["module"])
    qualname = payload.get("qualname")
    if qualname is not None:
        if not isinstance(qualname, str) or not qualname.strip():
            raise _SchemaError(
                "'qualname' must be a non-empty string when provided", ["qualname"]
            )
        if any(part == "" for part in qualname.split(".")):
            raise _SchemaError(
                f"'qualname' {qualname!r} contains an empty segment", ["qualname"]
            )
    raw_selection = payload.get("selection")
    selection: list[str] | None = None
    if raw_selection is not None:
        if not isinstance(raw_selection, list):
            raise _SchemaError("'selection' must be a list of names", ["selection"])
        selection = []
        for index, item in enumerate(raw_selection):
            if not isinstance(item, str) or not item:
                raise _SchemaError(
                    "selection entries must be non-empty strings",
                    ["selection", str(index)],
                )
            selection.append(item)
    return module_name, qualname, selection


def _base_result(module_name: str, qualname: str | None) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "module": module_name,
        "module_file": None,
        "qualname": qualname,
        "distributions": [],
        "tools": [],
        "diagnostics": [],
    }


def _import_target(result: dict[str, Any], module_name: str) -> tuple[Any, bool]:
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        result["diagnostics"].append(
            _diag(
                "import_error",
                f"could not import module {module_name!r}: {_error_text(exc)}",
                ["module"],
            )
        )
        return None, False
    result["module_file"] = _module_file(module)
    result["distributions"] = _distributions_for(module_name)
    return module, True


def _resolve_qualname(
    result: dict[str, Any], module: Any, qualname: str | None
) -> tuple[Any, bool]:
    if qualname is None:
        return module, True
    target = module
    walked: list[str] = []
    for part in qualname.split("."):
        walked.append(part)
        try:
            target = getattr(target, part)
        except AttributeError:
            result["diagnostics"].append(
                _diag(
                    "unknown_qualname",
                    f"{result['module']!r} has no attribute {'.'.join(walked)!r}",
                    ["qualname"],
                )
            )
            return None, False
    return target, True


def _filter_selection(
    result: dict[str, Any],
    candidates: list[dict[str, Any]],
    selection: list[str] | None,
) -> list[dict[str, Any]]:
    if selection is None:
        return candidates
    by_name = {candidate["name"]: candidate for candidate in candidates}
    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in selection:
        if name in seen:
            continue
        seen.add(name)
        candidate = by_name.get(name)
        if candidate is None:
            available = ", ".join(sorted(by_name)) or "(none)"
            result["diagnostics"].append(
                _diag(
                    "unknown_selection",
                    f"callable {name!r} is not offered by this target; "
                    f"available: {available}",
                    ["selection", name],
                )
            )
            continue
        chosen.append(candidate)
    return chosen


def _invalid_payload_result(payload: Any, exc: _SchemaError) -> dict[str, Any]:
    module_name = ""
    qualname = None
    if isinstance(payload, dict):
        raw_module = payload.get("module")
        if isinstance(raw_module, str):
            module_name = raw_module
        raw_qualname = payload.get("qualname")
        if isinstance(raw_qualname, str):
            qualname = raw_qualname
    result = _base_result(module_name, qualname)
    result["diagnostics"].append(_diag("invalid_payload", exc.message, exc.path))
    return result


def discover(payload: dict[str, Any]) -> dict[str, Any]:
    """Inspect *payload*'s module in the current (target) interpreter.

    The returned mapping is JSON-serializable and follows schema version 1:

    * ``module``, ``module_file``, ``qualname``
    * ``distributions``: standard distribution inventory entries
      (``{"name", "version"}``) providing the module's top-level package
    * ``tools``: one mapping per discovered callable with ``name`` (relative
      selection name), ``qualname`` (module-relative call path), ``kind``,
      ``resolution`` (``"attribute"`` or ``"instance_method"``),
      ``description``, ``is_async``, ``parameters`` (JSON Schema),
      ``output_schema`` (or ``None``) and ``diagnostics``
    * ``diagnostics``: module-level diagnostics

    Unsupported arguments, annotations and defaults are reported as
    error-level diagnostics; missing annotations are warnings.  No
    interpreter-side adapter or object conversion is generated.
    """
    try:
        module_name, qualname, selection = _validate_payload(payload)
    except _SchemaError as exc:
        return _invalid_payload_result(payload, exc)

    result = _base_result(module_name, qualname)
    module, ok = _import_target(result, module_name)
    if not ok:
        return result
    target, ok = _resolve_qualname(result, module, qualname)
    if not ok:
        return result

    candidates = _target_candidates(module, qualname, target)
    if not candidates and selection is None:
        label = qualname or module_name
        result["diagnostics"].append(
            _diag(
                "no_public_callables",
                f"{label!r} offers no public callables",
                ["module"] if qualname is None else ["qualname"],
            )
        )
        return result

    for candidate in _filter_selection(result, candidates, selection):
        result["tools"].append(_describe_callable(candidate))
    return result

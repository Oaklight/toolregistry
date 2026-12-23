"""Schema conversion and null-preservation helpers for tools."""

import copy
from collections.abc import Set as AbstractSet
from typing import Any


def _apply_flattened_parameters(
    result: dict[str, Any], parameters: dict[str, Any], api_format: str
) -> None:
    """Restore ToolRegistry's flattened schema into a provider definition.

    llm-rosetta sanitizes parameter schemas again when converting an IR tool
    definition.  Releases before 0.14 collapse multi-branch unions (such as
    ``float | list[float] | None``) to their first branch, dropping valid
    input shapes.  ToolRegistry already flattened and sanitized *parameters*
    at construction time, so use that schema for providers whose dialect
    accepts ``anyOf``/``oneOf`` (OpenAI Chat/Responses, Anthropic, Google
    Interactions).  When rosetta already produced the same schema
    (llm-rosetta#747 and later), nothing is replaced.

    Gemini is intentionally excluded: whatever rosetta emits for Google
    GenAI is kept.  Older rosetta releases collapse the union there; newer
    releases may preserve it, in which case Gemini follows rosetta.
    """
    if api_format == "openai-chat":
        target = result["function"]
        key = "parameters"
    elif api_format == "anthropic":
        target = result
        key = "input_schema"
    elif api_format in ("openai-responses", "google-interactions"):
        target = result
        key = "parameters"
    else:
        return

    if target.get(key) != parameters:
        target[key] = copy.deepcopy(parameters)


#: Schema keys whose value maps a name to a nested schema.
_NESTED_SCHEMA_MAP_KEYS: tuple[str, ...] = (
    "properties",
    "patternProperties",
    "dependentSchemas",
    "$defs",
    "definitions",
)

#: Schema keys whose value is a nested schema or a list of them.
_NESTED_SCHEMA_CHILD_KEYS: tuple[str, ...] = (
    "items",
    "additionalProperties",
    "additionalItems",
    "contains",
    "not",
    "if",
    "then",
    "else",
    "propertyNames",
    "prefixItems",
    "anyOf",
    "oneOf",
    "allOf",
)


def _gemini_rewrite_type_list(node: dict[str, Any]) -> None:
    """Rewrite one node's ``type`` list into Gemini's own spelling."""
    type_val = node.get("type")
    if not isinstance(type_val, list):
        return
    non_null = [t for t in type_val if t != "null"]
    if not non_null:
        return
    if len(non_null) > 1 and "anyOf" not in node:
        node.pop("type")
        node["anyOf"] = [{"type": str(t).upper()} for t in non_null]
    else:
        node["type"] = str(non_null[0]).upper()
    if len(non_null) < len(type_val):
        node["nullable"] = True


def _gemini_nullable_types(node: Any) -> None:
    """Rewrite ``type: [T, ...]`` nodes into Gemini's own spelling.

    Gemini's ``Schema`` takes a single type string per node, so a type list
    is not part of its dialect.  A single non-null type plus ``nullable``
    covers the common case; several non-null types become an ``anyOf`` of the
    same branches, which recent ``Schema`` protos accept and which keeps the
    values such a schema allows.

    Note:
        Only a literal ``type`` list reaches this rewrite.  An annotation such
        as ``float | list[float] | None`` is carried as ``anyOf`` through the
        IR, and its spelling is whatever the installed ``llm-rosetta``
        converter emits.  While that converter collapses a union to its first
        type (plus ``nullable``), the remaining branches are not recoverable
        here.

    The walk follows schema-bearing keys only, so literal data such as a
    ``default`` or ``enum`` value that happens to look like a schema node is
    left alone.
    """
    if not isinstance(node, dict):
        return
    _gemini_rewrite_type_list(node)
    for key in _NESTED_SCHEMA_MAP_KEYS:
        value = node.get(key)
        if isinstance(value, dict):
            for sub in value.values():
                _gemini_nullable_types(sub)
    for key in _NESTED_SCHEMA_CHILD_KEYS:
        value = node.get(key)
        if isinstance(value, dict):
            _gemini_nullable_types(value)
        elif isinstance(value, list):
            for sub in value:
                _gemini_nullable_types(sub)


_NULL_BRANCH: dict[str, str] = {"type": "null"}


def _allows_null(node: Any) -> bool:
    """Return whether a schema node admits ``null``."""
    if not isinstance(node, dict):
        return False
    type_val = node.get("type")
    if type_val == "null":
        return True
    if isinstance(type_val, list):
        return "null" in type_val
    return any(
        branch == _NULL_BRANCH
        for keyword in ("anyOf", "oneOf")
        for branch in node.get(keyword, [])
        if isinstance(branch, dict)
    )


def _add_null_branch(node: dict[str, Any]) -> None:
    """Re-admit ``null`` in a node that lost its null alternative."""
    type_val = node.get("type")
    if isinstance(type_val, list):
        if "null" not in type_val:
            node["type"] = [*type_val, "null"]
        return
    if isinstance(type_val, str):
        node.pop("type")
        node["anyOf"] = [{"type": type_val}, dict(_NULL_BRANCH)]
        return
    for keyword in ("anyOf", "oneOf"):
        if isinstance(node.get(keyword), list):
            node[keyword] = [*node[keyword], dict(_NULL_BRANCH)]
            return


def _restore_property_nulls(
    properties: dict[str, Any],
    original_props: dict[str, Any],
    required: AbstractSet[str],
) -> None:
    """Restore null branches for required properties of one object node."""
    for name, node in properties.items():
        node_original = original_props.get(name)
        if name in required and _allows_null(node_original):
            if not _allows_null(node):
                _add_null_branch(node)
        _restore_dropped_nulls(node, node_original)


def _restore_child_null(flattened: dict[str, Any], original: dict[str, Any], key: str):
    """Restore a null branch on one element schema (items/additionalProperties)."""
    child = flattened.get(key)
    child_original = original.get(key)
    if not isinstance(child, dict) or not isinstance(child_original, dict):
        return
    if _allows_null(child_original) and not _allows_null(child):
        _add_null_branch(child)
    _restore_dropped_nulls(child, child_original)


def _restore_dropped_nulls(flattened: Any, original: Any) -> None:
    """Re-admit null where the flatten pass dropped it but the tool accepts it.

    ``flatten_schema`` collapses every ``anyOf`` null branch, including the
    ones kept only for a required property or an element schema.  Those have
    no default, so their null branch is a real value; the pre-flatten schema
    is the only record of it.
    """
    if not isinstance(flattened, dict) or not isinstance(original, dict):
        return
    properties = flattened.get("properties")
    original_props = original.get("properties")
    if isinstance(properties, dict) and isinstance(original_props, dict):
        required = set(flattened.get("required") or ())
        _restore_property_nulls(properties, original_props, required)
    for key in ("items", "additionalProperties"):
        _restore_child_null(flattened, original, key)


TOOLCALL_REASON_PROPERTY: dict[str, str] = {
    "type": "string",
    "description": "Why you chose this tool and what you expect from it.",
}
"""Schema snippet injected into every tool's ``parameters.properties``
so that LLMs can articulate the rationale for each tool call.

Inspired by thought-augmented tool calling (https://arxiv.org/abs/2601.18282)
but uses a unique field name to avoid collisions with native tool parameters.
"""

"""Validation helpers for declarative tool configuration."""

from __future__ import annotations

import warnings
from typing import Any

from ..tools.validation import (
    MetadataFieldTypeError,
    ensure_optional_bool,
    ensure_optional_string,
)
from ._types import (
    ConfigError,
    ProfileConfig,
    ToolMetadataOverride,
)


def _string_or_error(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a string, got {type(value).__name__}.")
    return value


def _bool_or_error(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{label} must be a boolean, got {type(value).__name__}.")
    return value


def _pattern_tuple(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise ConfigError(f"{label} must be a string or a list of strings.")


def _validate_string_list(data: dict[str, Any], key: str) -> list[str]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(f"'{key}' must be a list, got {type(value).__name__}.")
    for i, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(
                f"'{key}[{i}]' must be a string, got {type(item).__name__}."
            )
    return value


def _build_profile_config(data: dict[str, Any], name: str) -> ProfileConfig:
    """Parse a single profile config entry.

    Args:
        data: Raw mapping for this profile.
        name: Profile name (for error messages).

    Returns:
        Parsed ``ProfileConfig``.

    Raises:
        ConfigError: If the data is invalid.
    """
    disable_tags = _validate_string_list(data, "disable_tags")
    enable = _validate_string_list(data, "enable")
    disable = _validate_string_list(data, "disable")
    return ProfileConfig(
        disable_tags=tuple(disable_tags),
        enable=tuple(enable),
        disable=tuple(disable),
    )


# --- tool_metadata section ---------------------------------------------------

#: Keys recognised under ``tool_metadata.<tool>``.  Anything else is likely a
#: typo and is warned about rather than silently dropped.
_KNOWN_TOOL_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "search_hint",
        "defer",
        "title",
        "read_only_hint",
        "destructive_hint",
        "idempotent_hint",
        "open_world_hint",
    }
)


def _build_tool_metadata(data: dict[str, Any]) -> dict[str, ToolMetadataOverride]:
    """Parse the ``tool_metadata`` section of a config file.

    Note:
        A missing or ``null`` field means "no override was declared" and is
        stored as ``None``.  That differs from
        :meth:`ToolRegistry.apply_metadata_config`, which skips ``None`` and
        keeps the registered value, and from
        :meth:`ToolRegistry.update_tool_metadata`, where ``None`` clears the
        field.  An explicit ``false`` is preserved.

    Args:
        data: Top-level config mapping.

    Returns:
        Dict mapping tool names to ``ToolMetadataOverride`` instances.

    Raises:
        ConfigError: If the section or any entry is malformed.
    """
    raw = data.get("tool_metadata", {})
    if not isinstance(raw, dict):
        raise ConfigError(
            f"'tool_metadata' must be a mapping, got {type(raw).__name__}."
        )
    overrides: dict[str, ToolMetadataOverride] = {}
    for tool_name, entry in raw.items():
        if not isinstance(entry, dict):
            raise ConfigError(
                f"'tool_metadata.{tool_name}' must be a mapping, "
                f"got {type(entry).__name__}."
            )
        unknown = sorted(set(entry) - _KNOWN_TOOL_METADATA_KEYS)
        if unknown:
            warnings.warn(
                f"Ignoring unrecognised key(s) under 'tool_metadata.{tool_name}': "
                f"{', '.join(unknown)}. Check for typos; an unrecognised key "
                f"silently drops the intended override.",
                UserWarning,
                stacklevel=2,
            )
        search_hint = entry.get("search_hint", "")
        if not isinstance(search_hint, str):
            raise ConfigError(
                f"'tool_metadata.{tool_name}.search_hint' must be a string."
            )
        title = entry.get("title")
        try:
            ensure_optional_string("title", title)
        except MetadataFieldTypeError:
            raise ConfigError(
                f"'tool_metadata.{tool_name}.title' must be a string."
            ) from None
        overrides[tool_name] = ToolMetadataOverride(
            search_hint=search_hint,
            defer=_optional_bool(entry, tool_name, "defer"),
            title=title,
            read_only_hint=_optional_bool(entry, tool_name, "read_only_hint"),
            destructive_hint=_optional_bool(entry, tool_name, "destructive_hint"),
            idempotent_hint=_optional_bool(entry, tool_name, "idempotent_hint"),
            open_world_hint=_optional_bool(entry, tool_name, "open_world_hint"),
        )
    return overrides


def _optional_bool(entry: dict[str, Any], tool_name: str, key: str) -> bool | None:
    """Read an optional boolean field from a ``tool_metadata`` entry.

    Args:
        entry: Raw mapping for a single tool's metadata override.
        tool_name: Tool name (used in error messages).
        key: Field name to read.

    Returns:
        The boolean value, or ``None`` when the key is absent or null.

    Raises:
        ConfigError: If the value is present and is not a boolean.
    """
    value = entry.get(key)
    try:
        ensure_optional_bool(key, value)
    except MetadataFieldTypeError:
        raise ConfigError(
            f"'tool_metadata.{tool_name}.{key}' must be a boolean."
        ) from None
    return value


# --- tool_parameters section ------------------------------------------------


def _build_tool_parameters(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Parse the ``tool_parameters`` section of a config file.

    Each entry replaces the published parameter schema for one route, keyed
    by the exact registered tool name.  The block is parsed here but applied
    by the consumer, after registration: this module has no registry, so a
    name that is not registered yet is kept as written rather than rejected.
    A consumer decides whether to apply, warn about, or skip an entry.

    A value must be a JSON object schema.  ``type`` may be absent,
    ``"object"``, or a list that contains ``"object"`` (``["object",
    "null"]``); any other type is rejected, because the request path only
    produces an object and a scalar or array schema would advertise
    arguments the server can never accept.

    Args:
        data: Top-level config mapping.

    Returns:
        Mapping of tool names to their object schemas.  The outer mapping
        and each schema are copied, so later mutation of the parsed config
        file data cannot change the returned configuration.

    Raises:
        ConfigError: If the section or any entry is malformed.
    """
    raw = data.get("tool_parameters", {})
    if not isinstance(raw, dict):
        raise ConfigError(
            f"'tool_parameters' must be a mapping, got {type(raw).__name__}."
        )
    parameters: dict[str, dict[str, Any]] = {}
    for tool_name, schema in raw.items():
        if not isinstance(schema, dict):
            raise ConfigError(
                f"'tool_parameters.{tool_name}' must be a mapping, "
                f"got {type(schema).__name__}."
            )
        _validate_parameter_schema(tool_name, schema)
        parameters[tool_name] = dict(schema)
    return parameters


def _validate_parameter_schema(tool_name: str, schema: dict[str, Any]) -> None:
    """Require *schema* to describe a JSON object.

    Args:
        tool_name: Entry name, used in error messages.
        schema: Raw schema mapping for one route.

    Raises:
        ConfigError: If ``type`` is not object-like or ``properties`` is
            not a mapping.
    """
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        object_like = "object" in schema_type
    else:
        object_like = schema_type in (None, "object")
    if not object_like:
        raise ConfigError(
            f"'tool_parameters.{tool_name}' must describe a JSON object "
            f"schema, got type {schema_type!r}."
        )
    properties = schema.get("properties")
    if properties is not None and not isinstance(properties, dict):
        raise ConfigError(
            f"'tool_parameters.{tool_name}.properties' must be a mapping."
        )

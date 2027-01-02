"""Config file loading, parsing, and validation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, cast

from ._sources import _build_skill_sources, _build_tool_source
from ._types import (
    ConfigError,
    ProfileConfig,
    SkillSource,
    ToolConfig,
    ToolSource,
)
from ._validation import (
    _bool_or_error,
    _build_profile_config,
    _build_tool_metadata,
    _build_tool_parameters,
    _validate_string_list,
)

__all__ = ["load_config", "save_config"]


def load_config(path: str | Path) -> ToolConfig:
    """Load and parse a tool configuration file.

    Supports JSONC (``.json``, ``.jsonc``) and YAML (``.yaml``, ``.yml``)
    formats.  The file format is auto-detected from the extension.

    Args:
        path: Path to the configuration file.

    Returns:
        Parsed and validated ``ToolConfig``.

    Raises:
        FileNotFoundError: If *path* does not exist.
        ConfigError: If the content is semantically invalid.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Config file not found: {p}")
    fmt = _detect_format(p)
    data = _parse_file(p, fmt)
    return _build_config(data, source=str(p))


def save_config(config: ToolConfig, path: str | Path) -> None:
    """Serialize a ``ToolConfig`` and write it to a file.

    The output format is auto-detected from the file extension:
    ``.json`` / ``.jsonc`` produce JSON, ``.yaml`` / ``.yml`` produce
    YAML.  Uses the vendored serializers so no external dependencies
    are required.

    Args:
        config: The configuration to serialize.
        path: Destination file path.

    Raises:
        ConfigError: If the file extension is unsupported.
    """
    import json

    p = Path(path)
    fmt = _detect_format(p)
    data = config.to_dict()

    if fmt == "jsonc":
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    else:
        from .._vendor.yaml import dump as yaml_dump

        text = yaml_dump(data)

    p.write_text(text, encoding="utf-8")


# --- format detection -------------------------------------------------------


def _detect_format(path: Path) -> Literal["jsonc", "yaml"]:
    suffix = path.suffix.lower()
    if suffix in (".json", ".jsonc"):
        return "jsonc"
    if suffix in (".yaml", ".yml"):
        return "yaml"
    raise ConfigError(
        f"Unsupported config file extension '{suffix}'. "
        "Expected .json, .jsonc, .yaml, or .yml."
    )


# --- raw parsing -------------------------------------------------------------


def _parse_file(path: Path, fmt: Literal["jsonc", "yaml"]) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if fmt == "jsonc":
        from .._vendor.jsonx import loads as jsonc_loads

        data = jsonc_loads(text)
    else:
        from .._vendor.yaml import load as yaml_load

        data = yaml_load(text)

    if not isinstance(data, dict):
        raise ConfigError(
            f"Config file must contain a mapping at the top level, "
            f"got {type(data).__name__}."
        )
    return data


# --- config building ---------------------------------------------------------


def _build_config(data: dict[str, Any], source: str) -> ToolConfig:
    mode = data.get("mode", "denylist")
    if mode not in ("denylist", "allowlist"):
        raise ConfigError(f"Invalid mode '{mode}'. Must be 'denylist' or 'allowlist'.")

    disabled = _validate_string_list(data, "disabled")
    enabled_list = _validate_string_list(data, "enabled")

    raw_tools = data.get("tools", [])
    if not isinstance(raw_tools, list):
        raise ConfigError(f"'tools' must be a list, got {type(raw_tools).__name__}.")

    tools: list[ToolSource] = []
    for i, entry in enumerate(raw_tools):
        if not isinstance(entry, dict):
            raise ConfigError(
                f"Tool entry at index {i} must be a mapping, "
                f"got {type(entry).__name__}."
            )
        tools.append(_build_tool_source(cast(dict[str, Any], entry), i))

    skills: tuple[SkillSource, ...] = _build_skill_sources(data)

    raw_profiles = data.get("profiles", {})
    if not isinstance(raw_profiles, dict):
        raise ConfigError(
            f"'profiles' must be a mapping, got {type(raw_profiles).__name__}."
        )
    profiles: dict[str, ProfileConfig] = {}
    for name, profile_data in raw_profiles.items():
        if not isinstance(profile_data, dict):
            raise ConfigError(
                f"Profile '{name}' must be a mapping, got {type(profile_data).__name__}."
            )
        profiles[name] = _build_profile_config(profile_data, name)

    tool_metadata = _build_tool_metadata(data)
    tool_parameters = _build_tool_parameters(data)

    think_augment = _bool_or_error(data.get("think_augment", False), "think_augment")
    raw_tool_discovery = data.get("tool_discovery")
    tool_discovery = (
        None
        if raw_tool_discovery is None
        else _bool_or_error(raw_tool_discovery, "tool_discovery")
    )

    return ToolConfig(
        mode=mode,
        disabled=tuple(disabled),
        enabled=tuple(enabled_list),
        tools=tuple(tools),
        skills=skills,
        source=source,
        profiles=profiles,
        tool_metadata=tool_metadata,
        tool_parameters=tool_parameters,
        think_augment=think_augment,
        tool_discovery=tool_discovery,
    )

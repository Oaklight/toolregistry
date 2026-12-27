"""Environment tool binding inspection and generation lifecycle hooks.

These helpers are the public seam a Server adapter uses to inspect an
environment-bound tool for route admission and to unbind/retire a generation
without touching private engine internals.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_REQUIRED_TEXT_FIELDS = (
    "environment_id",
    "generation_id",
    "interpreter",
    "source_id",
    "module",
    "tool_id",
)


@dataclass(frozen=True, slots=True)
class EnvironmentToolBinding:
    """Immutable public view of one environment-bound tool's binding.

    Attributes:
        environment_id: Stable execution environment identifier.
        generation_id: Immutable generation identifier within the environment.
        interpreter: Absolute target interpreter path (symlinks preserved).
        source_id: Stable source configuration identifier.
        module: Dotted target module name.
        qualname: Optional module-relative callable path.
        tool_id: Stable identifier for the bound export.
        schema: Normalized JSON Schema published by the tool.
        diagnostics: Discovery diagnostics recorded for this callable.
        output_schema: Optional derived output schema.
    """

    environment_id: str
    generation_id: str
    interpreter: str
    source_id: str
    module: str
    qualname: str | None
    tool_id: str
    schema: dict[str, Any]
    diagnostics: tuple[dict[str, Any], ...] = ()
    output_schema: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly mapping for route admission and diagnostics."""
        return {
            "environment_id": self.environment_id,
            "generation_id": self.generation_id,
            "interpreter": self.interpreter,
            "source_id": self.source_id,
            "module": self.module,
            "qualname": self.qualname,
            "tool_id": self.tool_id,
            "schema": copy.deepcopy(self.schema),
            "diagnostics": [copy.deepcopy(item) for item in self.diagnostics],
            "output_schema": (
                copy.deepcopy(self.output_schema)
                if self.output_schema is not None
                else None
            ),
        }


def _target_for_tool(tool: Any) -> Any:
    target = getattr(tool, "_environment_target", None)
    if target is not None:
        return target
    callable_obj = getattr(tool, "callable", None)
    target = getattr(callable_obj, "environment_target", None)
    if target is not None:
        return target
    return getattr(tool, "environment_target", None)


def _metadata_extra(tool: Any) -> dict[str, Any]:
    metadata = getattr(tool, "metadata", None)
    extra = getattr(metadata, "extra", None)
    return extra if isinstance(extra, dict) else {}


def _binding_field(
    target: Any, extra: dict[str, Any], key: str, default: Any = None
) -> Any:
    if target is not None and hasattr(target, key):
        return getattr(target, key)
    return extra.get(key, default)


def environment_binding_for_tool(tool: Any) -> EnvironmentToolBinding | None:
    """Return the environment binding for *tool*, or ``None`` for embedded tools.

    The binding is read from the attached ``EnvironmentTarget`` (preferred)
    and/or the tool's ``metadata.extra`` mapping, so namespace/requalified
    copies retain their identity.  Tool admission can rely on the returned
    ``tool_id``/``environment_id``/``generation_id``/``interpreter``/``schema``
    and diagnostics.
    """
    target = _target_for_tool(tool)
    extra = _metadata_extra(tool)
    metadata = getattr(tool, "metadata", None)
    source = getattr(metadata, "source", None)
    if target is None and source != "environment" and not extra.get("environment_id"):
        return None

    fields: dict[str, Any] = {}
    for key in _REQUIRED_TEXT_FIELDS:
        value = _binding_field(target, extra, key)
        if not isinstance(value, str) or not value:
            return None
        fields[key] = value

    qualname = _binding_field(target, extra, "qualname")
    if qualname is not None and not isinstance(qualname, str):
        return None

    raw_schema = _binding_field(target, extra, "schema")
    if not isinstance(raw_schema, dict):
        parameters = getattr(tool, "parameters", None)
        raw_schema = parameters if isinstance(parameters, dict) else {}
    schema = copy.deepcopy(raw_schema)

    raw_diagnostics = extra.get("diagnostics", ())
    diagnostics: list[dict[str, Any]] = []
    if isinstance(raw_diagnostics, (list, tuple)):
        for item in raw_diagnostics:
            if isinstance(item, dict):
                diagnostics.append(copy.deepcopy(item))

    raw_output = extra.get("output_schema")
    output_schema = copy.deepcopy(raw_output) if isinstance(raw_output, dict) else None

    return EnvironmentToolBinding(
        environment_id=fields["environment_id"],
        generation_id=fields["generation_id"],
        interpreter=fields["interpreter"],
        source_id=fields["source_id"],
        module=fields["module"],
        qualname=qualname,
        tool_id=fields["tool_id"],
        schema=schema,
        diagnostics=tuple(diagnostics),
        output_schema=output_schema,
    )


def _require_selector_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _normalize_tool_names(tool_names: Sequence[str] | None) -> set[str] | None:
    if tool_names is None:
        return None
    if isinstance(tool_names, (str, bytes)):
        raise ValueError("tool_names must be a sequence of tool names")
    names: set[str] = set()
    for index, name in enumerate(tool_names):
        if not isinstance(name, str) or not name:
            raise ValueError(f"tool_names[{index}] must be a non-empty string")
        names.add(name)
    return names


def _validate_unregister_selectors(
    environment_id: str | None,
    generation_id: str | None,
    tool_names: Sequence[str] | None,
) -> set[str] | None:
    if environment_id is None and generation_id is None and tool_names is None:
        raise ValueError(
            "at least one of environment_id, generation_id or tool_names is required"
        )
    if environment_id is not None:
        _require_selector_text(environment_id, "environment_id")
    if generation_id is not None:
        _require_selector_text(generation_id, "generation_id")
    return _normalize_tool_names(tool_names)


def _registry_tool_names(registry: Any) -> list[str]:
    """List all registered tool names, including disabled/bound tools."""
    list_tools = getattr(registry, "list_tools", None)
    get_tool = getattr(registry, "get_tool", None)
    if not callable(list_tools) or not callable(get_tool):
        raise TypeError("registry must expose list_tools() and get_tool()")
    try:
        return list(list_tools(include_disabled=True))
    except TypeError:
        # Registry-like test doubles may not accept the keyword.
        return list(list_tools())


def _registry_remover(registry: Any) -> Any:
    remover = getattr(registry, "unregister", None)
    if not callable(remover):
        remover = getattr(registry, "_unregister", None)
    if not callable(remover):
        raise TypeError("registry must expose unregister()/_unregister()")
    return remover


def _matches_selectors(
    binding: EnvironmentToolBinding,
    *,
    name: str,
    environment_id: str | None,
    generation_id: str | None,
    selected_names: set[str] | None,
) -> bool:
    if selected_names is not None and name not in selected_names:
        return False
    if environment_id is not None and binding.environment_id != environment_id:
        return False
    if generation_id is not None and binding.generation_id != generation_id:
        return False
    return True


def unregister_environment_tools(
    registry: Any,
    *,
    environment_id: str | None = None,
    generation_id: str | None = None,
    tool_names: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Unregister environment-bound tools matching the supplied selectors.

    Args:
        registry: Core ``ToolRegistry`` instance.
        environment_id: Optional environment selector.
        generation_id: Optional generation selector.
        tool_names: Optional explicit registry tool names to consider.

    Returns:
        Removed registry tool names in registration order.

    Raises:
        ValueError: If no selector is supplied or a selector is invalid.
        TypeError: If *registry* does not expose tool lookup/unregistration.
    """
    selected_names = _validate_unregister_selectors(
        environment_id, generation_id, tool_names
    )
    names = _registry_tool_names(registry)
    remover = _registry_remover(registry)
    removed: list[str] = []
    for name in names:
        tool = registry.get_tool(name)
        binding = environment_binding_for_tool(tool)
        if binding is None:
            continue
        if not _matches_selectors(
            binding,
            name=name,
            environment_id=environment_id,
            generation_id=generation_id,
            selected_names=selected_names,
        ):
            continue
        if remover(name):
            removed.append(name)
    return tuple(removed)


def remove_environment_group(
    engine: Any,
    environment_id: str,
    generation_id: str,
    *,
    wait: bool = True,
) -> bool:
    """Remove one generation's Core environment worker group.

    Returns ``True`` when a registered group was removed and ``False`` when no
    group was registered for the pair (idempotent retirement).
    """
    _require_selector_text(environment_id, "environment_id")
    _require_selector_text(generation_id, "generation_id")
    remover = getattr(engine, "_remove_environment_group", None)
    if not callable(remover):
        remover = getattr(engine, "remove_environment_group", None)
    if not callable(remover):
        raise TypeError("engine does not provide environment generation removal")
    groups = getattr(engine, "_environment_groups", None)
    if isinstance(groups, dict) and (environment_id, generation_id) not in groups:
        return False
    try:
        remover(environment_id, generation_id, wait=wait)
    except KeyError:
        return False
    return True


def retire_environment_generation(
    registry: Any,
    engine: Any,
    environment_id: str,
    generation_id: str,
    *,
    tool_names: Sequence[str] | None = None,
    wait: bool = True,
) -> tuple[str, ...]:
    """Unregister a generation's environment tools and remove its worker group.

    Idempotent: missing tools or an absent group are ignored.  Call after all
    leases for the generation are released.
    """
    removed = unregister_environment_tools(
        registry,
        environment_id=environment_id,
        generation_id=generation_id,
        tool_names=tool_names,
    )
    remove_environment_group(engine, environment_id, generation_id, wait=wait)
    return removed

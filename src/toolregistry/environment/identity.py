"""Stable identifiers for environment-bound sources and tools.

``source_id`` identifies a source configuration (module, optional qualified
path, selection and environment).  ``tool_id`` identifies one selected
callable within that source.  Both are deterministic SHA-256 digests of a
canonical JSON encoding so Core and Server can recompute them without shared
state.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence


def _canonical_digest(prefix: str, value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return prefix + hashlib.sha256(encoded).hexdigest()


def _normalize_selection(
    selection: Sequence[str] | None,
) -> list[str] | None:
    if selection is None:
        return None
    if isinstance(selection, (str, bytes)):
        raise TypeError("selection must be a sequence of callable names, not str")
    names: list[str] = []
    for item in selection:
        if not isinstance(item, str) or not item:
            raise ValueError("selection entries must be non-empty strings")
        names.append(item)
    return sorted(set(names))


def compute_source_id(
    *,
    environment_id: str | None = None,
    module: str,
    qualname: str | None = None,
    selection: Sequence[str] | None = None,
) -> str:
    """Return the stable identifier for a source configuration.

    Args:
        environment_id: Environment identifier, when the source is bound to
            one.
        module: Dotted module name.
        qualname: Optional qualified attribute path relative to *module*.
        selection: Optional explicit selection; order and duplicates do not
            affect the result.

    Returns:
        Identifier beginning with ``src_``.

    Raises:
        ValueError: If *module* is empty or a selection entry is invalid.
    """
    if not isinstance(module, str) or not module.strip():
        raise ValueError("module must be a non-empty string")
    if qualname is not None and (not isinstance(qualname, str) or not qualname.strip()):
        raise ValueError("qualname must be a non-empty string or None")
    if environment_id is not None and (
        not isinstance(environment_id, str) or not environment_id
    ):
        raise ValueError("environment_id must be a non-empty string or None")
    canonical = {
        "environment_id": environment_id,
        "module": module,
        "qualname": qualname or None,
        "selection": _normalize_selection(selection),
    }
    return _canonical_digest("src_", canonical)


def compute_tool_id(source_id: str, export: str) -> str:
    """Return the stable identifier for one selected export of *source_id*.

    Args:
        source_id: Identifier returned by :func:`compute_source_id`.
        export: Module-relative callable qualname (for example ``"run"`` or
            ``"Tools.run"``).

    Returns:
        Identifier beginning with ``tool_``.

    Raises:
        ValueError: If *source_id* or *export* is empty.
    """
    if not isinstance(source_id, str) or not source_id:
        raise ValueError("source_id must be a non-empty string")
    if not isinstance(export, str) or not export:
        raise ValueError("export must be a non-empty string")
    return _canonical_digest("tool_", {"source_id": source_id, "export": export})

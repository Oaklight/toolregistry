"""Skill root discovery and resource path helpers."""

from __future__ import annotations

import builtins
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .._vendor.skills import Skill, SkillError

#: Default cap for a single resource read, in bytes.
DEFAULT_MAX_RESOURCE_BYTES = 64 * 1024

#: Default cap for inlining resource content into an activation prompt.
DEFAULT_MAX_INLINE_BYTES = 64 * 1024

#: Hard cap on a caller-supplied resource read, so a skill cannot make the
#: process load an arbitrarily large file in one tool call.
MAX_RESOURCE_BYTES = 10 * 1024 * 1024

_RESOURCE_DIRS = {"scripts": "script", "references": "reference", "assets": "asset"}

Scope = Literal["system", "user", "project", "custom"]
ResourceKind = Literal["script", "reference", "asset", "other"]


class SkillNotFoundError(SkillError):
    """Raised when a skill name is not registered."""


class SkillResourceError(SkillError):
    """Raised when a skill resource is missing, unsafe, or too large."""


@dataclass(frozen=True)
class SkillRoot:
    """A directory that may contain skills.

    Attributes:
        path: Root directory.  Expanded and resolved on construction.
        scope: Precedence bucket used for reporting.  Lower-precedence
            buckets are discovered first.
        recursive: Whether to walk nested directories under *path*.
    """

    path: Path
    scope: Scope = "custom"
    recursive: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path).expanduser().resolve())


@dataclass(frozen=True)
class SkillResource:
    """A file bundled with a skill.

    Attributes:
        path: Path relative to the skill directory, using ``/`` separators.
        kind: ``"script"``, ``"reference"``, ``"asset"``, or ``"other"``.
        size: File size in bytes.
    """

    path: str
    kind: ResourceKind
    size: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize the resource description."""
        return {"path": self.path, "kind": self.kind, "size": self.size}


def default_skill_roots(
    project_dir: str | Path | None = None,
) -> builtins.list[SkillRoot]:
    """Return the conventional Agent Skills roots, lowest precedence first.

    The order is deliberate: later roots replace earlier skills with the same
    name when discovery uses ``override=True``, so a project skill beats a
    user skill and a user skill beats a system skill.

    Supported defaults:

    * ``/etc/agents/skills`` and ``/usr/local/share/agents/skills`` (system)
    * ``~/.codex/skills/.system`` (system)
    * ``~/.agents/skills``, ``~/.codex/skills``, ``~/.claude/skills`` (user)
    * ``<project>/.claude/skills``, ``<project>/.codex/skills``,
      ``<project>/.agents/skills`` (project)

    ``TOOLREGISTRY_SKILLS_PATH`` (or ``AGENT_SKILLS_PATH``) adds
    ``os.pathsep``-separated custom roots with the highest precedence.

    Args:
        project_dir: Project root.  Defaults to the current working directory.

    Returns:
        Existing and conventional roots, deduplicated by resolved path.
    """
    home = Path.home()
    project = Path(project_dir or Path.cwd()).expanduser().resolve()

    candidates: builtins.list[tuple[Path, Scope, bool]] = [
        (Path("/etc/agents/skills"), "system", True),
        (Path("/usr/local/share/agents/skills"), "system", True),
        (home / ".codex" / "skills" / ".system", "system", True),
        (home / ".agents" / "skills", "user", True),
        (home / ".codex" / "skills", "user", True),
        (home / ".claude" / "skills", "user", True),
        (project / ".claude" / "skills", "project", True),
        (project / ".codex" / "skills", "project", True),
        (project / ".agents" / "skills", "project", True),
    ]

    extra = os.environ.get("TOOLREGISTRY_SKILLS_PATH") or os.environ.get(
        "AGENT_SKILLS_PATH"
    )
    if extra:
        candidates.extend(
            (Path(entry), "custom", True)
            for entry in extra.split(os.pathsep)
            if entry.strip()
        )

    roots: builtins.list[SkillRoot] = []
    seen: set[Path] = set()
    for path, scope, recursive in candidates:
        resolved = path.expanduser().resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        roots.append(SkillRoot(resolved, scope=scope, recursive=recursive))
    return roots


def _skill_root(skill: Skill) -> Path:
    if skill.path is None:
        raise SkillResourceError(
            f"Skill {skill.name!r} was parsed from text and has no resources"
        )
    return skill.path.resolve()


def _has_skill_md(path: Path) -> bool:
    """Return whether *path* holds a ``SKILL.md`` in any accepted spelling."""
    for name in ("SKILL.md", "skill.md"):
        if (path / name).is_file():
            return True
    try:
        return any(
            entry.name.lower() == "skill.md" and entry.is_file()
            for entry in path.iterdir()
        )
    except OSError:
        return False


def _candidate_dirs(path: Path, recursive: bool) -> builtins.list[Path]:
    """Return the skill directories ``discover()`` will try to load.

    Mirrors the vendored precedence: a collection root's skill children win
    over the root's own ``SKILL.md``.
    """
    try:
        if not path.exists():
            return []
        if path.is_file():
            return [path.parent] if path.name.lower() == "skill.md" else []
        candidates = _walk_candidates(path, recursive)
        if not candidates and _has_skill_md(path):
            return [path]
        return candidates
    except OSError:
        return []


def _walk_candidates(path: Path, recursive: bool) -> builtins.list[Path]:
    """List child skill directories, recursively or one level deep."""
    if recursive:
        return list(_walk_skill_dirs(path))
    return [
        child
        for child in sorted(item for item in path.iterdir() if item.is_dir())
        if _has_skill_md(child)
    ]


def _walk_skill_dirs(root: Path) -> Iterator[Path]:
    """Yield directories below *root* that contain a ``SKILL.md``."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        current = Path(dirpath)
        if current == root:
            continue
        if any(name.lower() == "skill.md" for name in filenames):
            yield current
            dirnames.clear()


def _ensure_inline_resources_safe(skill: Skill) -> None:
    """Refuse to inline a resource that resolves outside the skill directory."""
    root = _skill_root(skill)
    for path in (*skill.scripts, *skill.references, *skill.assets):
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError as exc:
            raise SkillResourceError(
                f"Resource {path} escapes the skill directory"
            ) from exc
        _safe_resource_path(root, relative)


def _safe_resource_path(root: Path, relative: str) -> Path:
    if not relative or "\x00" in relative:
        raise SkillResourceError("Resource path must not be empty or contain NUL")
    candidate = Path(relative)
    if candidate.is_absolute():
        raise SkillResourceError(f"Resource path must be relative, got {relative!r}")
    if any(part == ".." for part in candidate.parts):
        raise SkillResourceError(
            f"Resource path must stay inside the skill directory, got {relative!r}"
        )
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise SkillResourceError(
            f"Resource path escapes the skill directory: {relative!r}"
        ) from exc
    return resolved


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0

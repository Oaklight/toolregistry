"""File-backed API key store.

Keys entered in the admin panel are persisted as a JSON object mapping an
environment-variable name to its value, and applied to ``os.environ`` when a
process starts.  The environment always wins, so an operator can still
override a stored key per process (a container env file, a CI secret).

The file is created with owner-only permissions.  The store never logs a
value and the admin API only ever returns a masked form.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Environment variable that points at the store file.
ENV_STORE_PATH = "TOOLREGISTRY_KEYS_FILE"

#: A key name must be a valid environment-variable identifier: the panel
#: writes it to ``os.environ`` and passes it to the tool processes.
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Longest accepted value; a key is a token, not a document.
MAX_VALUE_LENGTH = 8192

#: Characters kept visible at each end of a masked value.
MASK_VISIBLE = 4


def default_key_store_path() -> Path:
    """Return the default store location for this user.

    Returns:
        ``$XDG_CONFIG_HOME/toolregistry/api-keys.json`` (or
        ``~/.config/toolregistry/api-keys.json``).
    """
    override = os.environ.get(ENV_STORE_PATH)
    if override:
        return Path(override).expanduser()
    config_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base / "toolregistry" / "api-keys.json"


def validate_key_name(name: str) -> str:
    """Validate and return an environment-variable name.

    Args:
        name: The candidate name.

    Returns:
        The name unchanged.

    Raises:
        ValueError: If the name is not a valid environment-variable
            identifier.
    """
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ValueError(
            f"invalid key name {name!r}; expected an environment-style name "
            "such as BRAVE_API_KEY"
        )
    return name


def mask_value(value: str) -> str:
    """Return a display form that never reveals the whole value.

    Args:
        value: The secret.

    Returns:
        ``"…"`` for a very short value, otherwise the first and last
        :data:`MASK_VISIBLE` characters separated by an ellipsis.
    """
    if not value:
        return ""
    if len(value) <= MASK_VISIBLE * 2:
        return "…"
    return f"{value[:MASK_VISIBLE]}…{value[-MASK_VISIBLE:]}"


class KeyStore:
    """A JSON file of ``NAME -> value`` API keys.

    Args:
        path: Store file.  Defaults to :func:`default_key_store_path`.

    The store is re-read on every access, so several admin processes can
    share one file and an external edit is picked up immediately.
    """

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path).expanduser() if path else default_key_store_path()

    # ---------------------------------------------------------------- disk

    def load(self) -> dict[str, str]:
        """Return the stored keys.

        Returns:
            A mapping of name to value.  An empty mapping when the file does
            not exist; a corrupt file is logged and treated as empty so the
            panel stays usable.
        """
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            logger.warning("Cannot read API key store %s: %s", self.path, exc)
            return {}
        if not raw.strip():
            return {}
        try:
            data: Any = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("API key store %s is not valid JSON", self.path)
            return {}
        if not isinstance(data, dict):
            logger.warning("API key store %s must be a JSON object", self.path)
            return {}
        return {
            str(name): str(value)
            for name, value in data.items()
            if isinstance(name, str) and isinstance(value, str)
        }

    def _write(self, data: dict[str, str]) -> None:
        """Write *data* atomically with owner-only permissions."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------- access

    def names(self) -> list[str]:
        """Return the stored key names, sorted."""
        return sorted(self.load())

    def get(self, name: str) -> str | None:
        """Return one stored value, or ``None``."""
        return self.load().get(validate_key_name(name))

    def set(self, name: str, value: str) -> None:
        """Store *value* under *name*.

        Args:
            name: Environment-style key name.
            value: The secret; surrounding whitespace is stripped.

        Raises:
            ValueError: If the name is invalid or the value is empty or too
                long.
        """
        validate_key_name(name)
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value must not be empty")
        if len(cleaned) > MAX_VALUE_LENGTH:
            raise ValueError(f"value exceeds {MAX_VALUE_LENGTH} characters")
        data = self.load()
        data[name] = cleaned
        self._write(data)

    def delete(self, name: str) -> bool:
        """Remove *name*.

        Returns:
            ``True`` when an entry was removed, ``False`` when it was absent.
        """
        validate_key_name(name)
        data = self.load()
        if name not in data:
            return False
        del data[name]
        self._write(data)
        return True

    # ------------------------------------------------------------ process

    def apply_to_environ(self, environ: Any = None, *, override: bool = False) -> list[str]:
        """Copy stored keys into a process environment.

        A value already present in the environment is kept unless *override*
        is true, so an explicit process setting still wins.

        Args:
            environ: Mapping to update; defaults to ``os.environ``.
            override: Replace values that already exist.

        Returns:
            The names that were written.
        """
        target = os.environ if environ is None else environ
        applied: list[str] = []
        for name, value in self.load().items():
            if not _NAME_RE.match(name):
                continue
            if not override and name in target:
                continue
            target[name] = value
            applied.append(name)
        if applied:
            logger.info(
                "Applied %d API key(s) from %s to the environment",
                len(applied),
                self.path,
            )
        return applied

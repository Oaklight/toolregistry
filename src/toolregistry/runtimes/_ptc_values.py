"""Explicit PTC/codecell value boundary for target-environment tools.

Codecell 0.4.x transports tool arguments and results as line-delimited JSON
with a broader tagged Python value set (``datetime``, ``date``, ``time``,
``timedelta``, ``Decimal``, ``UUID``, ``Path``, ``set``, ``frozenset``,
``bytes``, ``bytearray``) and a 1 MiB per-tool-value cap.  Target environment
workers accept a strict JSON subset (null, bool, integer, finite float,
string, array, string-keyed object) inside their 16 MiB frame limit and reject
cycles, non-finite values, implicit key coercion and unsupported objects with
a path.

This module defines the boundary between the two contracts:

* Environment-bound arguments are validated before enqueue against the
  strict target contract.  Codecell tagged values are rejected with their
  path; they are never silently rewritten.
* Environment-bound results are validated against the same strict contract
  and must also fit the codecell wire limit; an oversized result is rejected
  explicitly before codecell reports a generic codec failure.
* Host-side environment handles are wrapped so cancellation and retention
  follow the PTC execution scope and never cross the codecell wire.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from ..executor._environment_worker import (
    MAX_FRAME_BYTES,
    EnvironmentValueError,
    normalize_json_value,
)
from ..executor._execution_scope import (
    ENVIRONMENT_LEAF_SLOT,
    ExecutionScope,
    current_scope,
)
from ..executor._protocol import ExecutionHandle
from ..executor._types import HandleStatus

#: Codecell 0.4.x per-tool-value wire limit (also ``codecell.MAX_TOOL_VALUE_BYTES``).
CODECELL_MAX_TOOL_VALUE_BYTES = 1_048_576

#: Target environment worker frame ceiling (stable contract constant).
TARGET_MAX_FRAME_BYTES = MAX_FRAME_BYTES

_CODECELL_TAGGED_NAMES = (
    "datetime, date, time, timedelta, Decimal, UUID, Path, set, frozenset, "
    "bytes, bytearray"
)


class PtcValueError(RuntimeError):
    """A PTC value cannot cross the target/codecell boundary.

    Attributes:
        path: Rooted path (``$`` for the value root) naming the offending part.
        code: Stable machine-readable error code.
    """

    def __init__(
        self,
        message: str,
        *,
        path: str = "$",
        code: str = "ptc_value_rejected",
    ) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.code = code


def _validate_strict(
    value: Any,
    *,
    what: str,
    tool_name: str,
    code: str,
) -> Any:
    try:
        normalized = normalize_json_value(value, path="$")
    except EnvironmentValueError as exc:
        raise PtcValueError(
            f"{what} for environment tool {tool_name!r} is not representable "
            f"in the target strict JSON contract ({exc}); codecell wire values "
            f"({_CODECELL_TAGGED_NAMES}) and non-JSON values are rejected, "
            "not rewritten",
            path=exc.path,
            code=code,
        ) from exc
    return normalized


def validate_environment_arguments(tool_name: str, arguments: Any) -> None:
    """Validate PTC arguments for a target tool before enqueue.

    The target contract accepts only JSON-native values with string object
    keys, finite floats and no cycles.  Values arrive from codecell already
    decoded (for example a ``datetime`` or ``set``); those are rejected here
    with their rooted path rather than coerced.

    Raises:
        PtcValueError: With ``.path`` when the value violates the contract.
    """
    if type(arguments) is not dict:
        raise PtcValueError(
            "environment tool arguments must be an object",
            path="$",
            code="ptc_arguments_invalid",
        )
    normalized = _validate_strict(
        arguments,
        what="argument",
        tool_name=tool_name,
        code="ptc_argument_rejected",
    )
    try:
        encoded = json.dumps(
            normalized,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise PtcValueError(
            f"arguments for environment tool {tool_name!r} are not JSON encodable: {exc}",
            path="$",
            code="ptc_argument_rejected",
        ) from exc
    if len(encoded) > TARGET_MAX_FRAME_BYTES:
        raise PtcValueError(
            f"arguments for environment tool {tool_name!r} encode to "
            f"{len(encoded)} bytes, exceeding the target frame limit of "
            f"{TARGET_MAX_FRAME_BYTES} bytes",
            path="$",
            code="ptc_arguments_too_large",
        )


def _codecell_limit_and_dumps() -> tuple[int, Any]:
    try:
        from codecell import MAX_TOOL_VALUE_BYTES

        limit = int(MAX_TOOL_VALUE_BYTES)
    except Exception:
        limit = CODECELL_MAX_TOOL_VALUE_BYTES
    try:
        from codecell.ipc._wire import dumps as codecell_dumps
    except Exception:
        codecell_dumps = None
    return limit, codecell_dumps


def validate_environment_result(tool_name: str, value: Any) -> Any:
    """Validate a target result before it is returned to codecell.

    The value must satisfy the strict target JSON contract and fit the
    codecell per-tool-value wire limit.  Codecell tagged values or other
    non-JSON objects are rejected rather than converted.

    Returns:
        The original value (never a rewritten copy).

    Raises:
        PtcValueError: With ``.path`` and ``.code`` when invalid/oversized.
    """
    _validate_strict(
        value,
        what="result",
        tool_name=tool_name,
        code="ptc_result_rejected",
    )
    limit, codecell_dumps = _codecell_limit_and_dumps()
    try:
        if codecell_dumps is not None:
            encoded = codecell_dumps(value, max_bytes=limit)
        else:
            encoded = json.dumps(value, ensure_ascii=True)
            size = len(encoded.encode("utf-8"))
            if size > limit:
                raise TypeError(
                    f"encoded payload is {size} bytes, limit is {limit} bytes"
                )
    except Exception as exc:
        message = str(exc)
        if "limit" in message or "encoded payload" in message:
            raise PtcValueError(
                f"result from environment tool {tool_name!r} exceeds the "
                f"codecell tool-value limit of {limit} bytes (target frames "
                f"allow {TARGET_MAX_FRAME_BYTES} bytes); return a smaller "
                "JSON value",
                path="$",
                code="ptc_result_too_large",
            ) from exc
        raise PtcValueError(
            f"result from environment tool {tool_name!r} cannot cross the "
            f"codecell wire: {exc}",
            path="$",
            code="ptc_result_not_encodable",
        ) from exc
    return value


class ScopedEnvironmentHandle(ExecutionHandle):
    """Host-side wrapper keeping an environment handle inside the PTC scope.

    The underlying environment handle is never exposed to codecell.  The
    wrapper registers with the execution scope so cancellation cancels the
    leaf, and retains the scope state until the underlying handle finishes
    (actual cleanup), not merely until a host wait timeout fires.
    """

    def __init__(
        self,
        inner: ExecutionHandle,
        scope: ExecutionScope,
        tool_name: str,
    ) -> None:
        self._inner = inner
        self._scope = scope
        self._tool_name = tool_name
        self._release_lock = threading.Lock()
        self._released = False
        self.ancestry = scope.ancestry
        self.parent_execution_id = scope.parent_id
        self.ptc_invocation_id = scope.ptc_invocation_id
        self.execution_scope = scope
        self._token: int | None = scope.register_handle(self)
        future = getattr(inner, "_future", None)
        add_done = getattr(future, "add_done_callback", None)
        self._future_attached = callable(add_done)
        if self._future_attached and callable(add_done):
            add_done(self._on_future_done)

    def _on_future_done(self, _future: Any) -> None:
        self._release()

    def _release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
            token = self._token
            self._token = None
        if token is not None:
            self._scope.unregister_handle(token)

    def _release_without_future(self) -> None:
        if not self._future_attached:
            self._release()

    @property
    def execution_id(self) -> str:
        return self._inner.execution_id

    def cancel(self) -> bool:
        return self._inner.cancel()

    def status(self) -> HandleStatus:
        return self._inner.status()

    def result(self, timeout: float | None = None) -> Any:
        try:
            value = self._inner.result(timeout)
        except BaseException:
            self._release_without_future()
            raise
        try:
            return validate_environment_result(self._tool_name, value)
        finally:
            self._release_without_future()

    async def result_async(self, timeout: float | None = None) -> Any:
        try:
            value = await self._inner.result_async(timeout)
        except BaseException:
            self._release_without_future()
            raise
        try:
            return validate_environment_result(self._tool_name, value)
        finally:
            self._release_without_future()

    def on_progress(self, callback: Any) -> Any:
        return self._inner.on_progress(callback)


def _merge_timeout(existing: Any, remaining: float) -> float:
    if existing is None:
        return remaining
    if isinstance(existing, bool) or not isinstance(existing, (int, float)):
        return remaining
    return min(float(existing), remaining)


def bind_environment_submission(environment: Any, tool_name: str) -> Any:
    """Wrap an environment submission callback with PTC scope semantics.

    Without an active execution scope the callback is invoked unchanged so
    direct calls keep the existing routing fast path.
    """

    def submit(kwargs: dict[str, Any], **options: Any) -> ExecutionHandle:
        scope = current_scope()
        if scope is None:
            return environment(kwargs, **options)
        scope.raise_if_unavailable()
        scope.check_sync_wait((ENVIRONMENT_LEAF_SLOT,))
        validate_environment_arguments(tool_name, kwargs)
        remaining = scope.remaining_timeout()
        merged = dict(options)
        merged["execution_id"] = scope.execution_id
        if remaining is not None:
            merged["timeout"] = _merge_timeout(merged.get("timeout"), remaining)
            merged["execution_timeout"] = _merge_timeout(
                merged.get("execution_timeout"), remaining
            )
            merged["queue_timeout"] = _merge_timeout(
                merged.get("queue_timeout"), remaining
            )
        handle = environment(kwargs, **merged)
        return ScopedEnvironmentHandle(handle, scope, tool_name)

    return submit

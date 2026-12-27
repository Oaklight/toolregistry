"""Cross-interpreter environment worker bootstrap, framed IPC and host client.

This module is both:

* a stdlib-only bootstrap script launched in a target interpreter with
  ``python -I /absolute/path/_environment_worker.py --fd N --generation G``;
* a private host-side client used by :class:`ExecutionEngine` and V2 discovery.

The bootstrap section executes before any toolregistry import, so the target
interpreter needs no ToolRegistry installation or SDK.
"""

from __future__ import annotations

import argparse
import asyncio
import heapq
import importlib
import importlib.util
import inspect
import json
import math
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from concurrent.futures import (
    CancelledError as _FutureCancelledError,
)
from concurrent.futures import (
    Future,
)
from concurrent.futures import (
    TimeoutError as FuturesTimeoutError,
)
from dataclasses import dataclass
from typing import Any, NoReturn

# ---------------------------------------------------------------------------
# Protocol constants and errors (stdlib-only section)
# ---------------------------------------------------------------------------

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 16 * 1024 * 1024
DEFAULT_REQUIRED_CAPABILITIES = ("call",)
WORKER_CAPABILITIES = ("call", "cancel", "discover")
_HEADER = struct.Struct("!I")
_MAX_VALUE_DEPTH = 512
_MAX_ERROR_MESSAGE = 65536
_MAX_PENDING = 256
_FINALIZED_ID_LIMIT = 1024
_TAIL_LIMIT = 65536
DEFAULT_MAX_ENVIRONMENT_WORKERS = 16
_BUDGET_POLL_INTERVAL = 0.05


class EnvironmentError(RuntimeError):
    """Base class for environment-worker boundary failures."""


class EnvironmentProtocolError(EnvironmentError):
    """Framing or protocol violation; ``outcome_unknown`` marks dispatched calls."""

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class EnvironmentHandshakeError(EnvironmentProtocolError):
    """Worker hello did not match launch expectations."""


class EnvironmentValueError(EnvironmentError):
    """A value violated the JSON boundary contract."""

    def __init__(self, message: str, *, path: str = "$") -> None:
        super().__init__(f"{path}: {message}")
        self.path = path


class EnvironmentCallError(EnvironmentError):
    """Structured error reported by the target worker."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        path: str | None = None,
        exception_type: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.path = path
        self.exception_type = exception_type


class EnvironmentWorkerLost(EnvironmentError):
    """Worker was lost before an outcome was produced."""


class EnvironmentUnknownOutcome(EnvironmentWorkerLost):
    """A dispatched call lost its worker; side effects are unknown (never replay)."""


class EnvironmentAffinityLost(EnvironmentWorkerLost):
    """A stateful affinity binding was invalidated by worker loss."""


class EnvironmentQueueFull(RuntimeError):
    """Environment worker admission limit reached."""


# ---------------------------------------------------------------------------
# Strict JSON value validation and framing
# ---------------------------------------------------------------------------


def _child_path(path: str, key: str) -> str:
    if key.isidentifier():
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key)}]"


def _normalize_object(
    value: dict[Any, Any], path: str, depth: int, active: set[int]
) -> dict[str, Any]:
    ident = id(value)
    if ident in active:
        raise EnvironmentValueError("cycle detected", path=path)
    active.add(ident)
    try:
        result: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise EnvironmentValueError(
                    f"object keys must be strings, got {type(key).__name__}",
                    path=path,
                )
            child = _child_path(path, key)
            result[key] = normalize_json_value(
                item, path=child, _depth=depth + 1, _active=active
            )
        return result
    finally:
        active.remove(ident)


def _normalize_array(
    value: list[Any] | tuple[Any, ...], path: str, depth: int, active: set[int]
) -> list[Any]:
    ident = id(value)
    if ident in active:
        raise EnvironmentValueError("cycle detected", path=path)
    active.add(ident)
    try:
        return [
            normalize_json_value(
                item, path=f"{path}[{index}]", _depth=depth + 1, _active=active
            )
            for index, item in enumerate(value)
        ]
    finally:
        active.remove(ident)


def normalize_json_value(
    value: Any,
    *,
    path: str = "$",
    _depth: int = 0,
    _active: set[int] | None = None,
) -> Any:
    """Validate and copy *value* under the environment JSON contract.

    Raises:
        EnvironmentValueError: With the offending ``.path`` when the value is
            cyclic, non-finite, non-string-keyed, or an unsupported object.
    """
    active = _active if _active is not None else set()
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is str:
        return value
    if kind is float:
        if not math.isfinite(value):
            raise EnvironmentValueError("non-finite float is not allowed", path=path)
        return value
    if kind in (list, tuple):
        if _depth >= _MAX_VALUE_DEPTH:
            raise EnvironmentValueError("value nesting limit exceeded", path=path)
        return _normalize_array(value, path, _depth, active)
    if kind is dict:
        if _depth >= _MAX_VALUE_DEPTH:
            raise EnvironmentValueError("value nesting limit exceeded", path=path)
        return _normalize_object(value, path, _depth, active)
    raise EnvironmentValueError(f"unsupported value type: {kind.__name__}", path=path)


def validate_envelope(message: Any) -> None:
    """Validate the exact ``type``/``request_id``/``payload`` envelope."""
    if type(message) is not dict:
        raise EnvironmentProtocolError("frame must be a JSON object")
    if set(message) != {"type", "request_id", "payload"}:
        raise EnvironmentProtocolError(
            "malformed envelope: expected exactly type, request_id and payload"
        )
    mtype = message["type"]
    request_id = message["request_id"]
    payload = message["payload"]
    if type(mtype) is not str or not mtype:
        raise EnvironmentProtocolError("envelope type must be a non-empty string")
    if type(payload) is not dict:
        raise EnvironmentProtocolError("envelope payload must be an object")
    if mtype == "hello":
        if request_id is not None:
            raise EnvironmentProtocolError("hello request_id must be null")
    elif type(request_id) is not str or not request_id:
        raise EnvironmentProtocolError("envelope request_id must be a non-empty string")


def _reject_json_constant(name: str) -> Any:
    raise EnvironmentProtocolError(f"non-finite JSON number rejected: {name}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise EnvironmentProtocolError(f"duplicate object key rejected: {key!r}")
        obj[key] = value
    return obj


def encode_frame(
    message: dict[str, Any], *, max_frame_bytes: int = MAX_FRAME_BYTES
) -> bytes:
    """Encode one validated message as a 4-byte BE length + UTF-8 JSON frame."""
    validate_envelope(message)
    normalized = normalize_json_value(message)
    payload = json.dumps(
        normalized, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8")
    size = len(payload)
    if size == 0:
        raise EnvironmentProtocolError("zero-length frame rejected")
    if size > max_frame_bytes:
        raise EnvironmentProtocolError(
            f"frame length {size} exceeds maximum {max_frame_bytes}"
        )
    return _HEADER.pack(size) + payload


def decode_frame_body(
    body: bytes, *, max_frame_bytes: int = MAX_FRAME_BYTES
) -> dict[str, Any]:
    """Decode one frame body, rejecting malformed JSON, duplicates and values."""
    size = len(body)
    if size == 0:
        raise EnvironmentProtocolError("zero-length frame rejected")
    if size > max_frame_bytes:
        raise EnvironmentProtocolError(
            f"frame length {size} exceeds maximum {max_frame_bytes}"
        )
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EnvironmentProtocolError(f"frame is not valid UTF-8: {exc}") from exc
    try:
        obj = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except EnvironmentProtocolError:
        raise
    except (ValueError, RecursionError) as exc:
        raise EnvironmentProtocolError(f"malformed JSON frame: {exc}") from exc
    if type(obj) is not dict:
        raise EnvironmentProtocolError("frame JSON must be an object")
    validate_envelope(obj)
    try:
        return normalize_json_value(obj)
    except EnvironmentValueError as exc:
        raise EnvironmentProtocolError(f"invalid frame value: {exc}") from exc


def _recv_exact(sock: socket.socket, size: int, *, allow_eof: bool) -> bytes | None:
    chunks = bytearray()
    while len(chunks) < size:
        try:
            data = sock.recv(size - len(chunks))
        except InterruptedError:
            continue
        except TimeoutError:
            raise
        except OSError as exc:
            raise EnvironmentProtocolError(f"socket read failed: {exc}") from exc
        if not data:
            if allow_eof and not chunks:
                return None
            raise EnvironmentProtocolError(
                f"truncated frame: expected {size} bytes, got {len(chunks)}"
            )
        chunks.extend(data)
    return bytes(chunks)


class FrameChannel:
    """Length-prefixed UTF-8 JSON object channel over a stream socket."""

    def __init__(
        self, sock: socket.socket, *, max_frame_bytes: int = MAX_FRAME_BYTES
    ) -> None:
        self._sock = sock
        self._max_frame_bytes = max_frame_bytes

    def send_message(self, message: dict[str, Any]) -> None:
        frame = encode_frame(message, max_frame_bytes=self._max_frame_bytes)
        try:
            self._sock.sendall(frame)
        except TimeoutError:
            raise
        except OSError as exc:
            raise EnvironmentProtocolError(f"frame write failed: {exc}") from exc

    def recv_message(self) -> dict[str, Any]:
        header = _recv_exact(self._sock, _HEADER.size, allow_eof=True)
        if header is None:
            raise EOFError
        (size,) = _HEADER.unpack(header)
        if size == 0:
            raise EnvironmentProtocolError("zero-length frame rejected")
        if size > self._max_frame_bytes:
            raise EnvironmentProtocolError(
                f"frame length {size} exceeds maximum {self._max_frame_bytes}"
            )
        body = _recv_exact(self._sock, size, allow_eof=False)
        if body is None:  # pragma: no cover - defensive
            raise EOFError
        return decode_frame_body(body, max_frame_bytes=self._max_frame_bytes)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Target-side bootstrap (stdlib-only; executed before host imports)
# ---------------------------------------------------------------------------


class _WorkerCancelled(Exception):
    """Internal cooperative cancellation signal in the target process."""


class _DiscoveryUnavailable(RuntimeError):
    """The optional V2 discovery module could not be loaded."""


class _InstanceError(RuntimeError):
    """A lazy owner-class instance could not be constructed in the worker."""

    def __init__(self, message: str, exception_type: str | None = None) -> None:
        super().__init__(message)
        self.exception_type = exception_type


def _truncate_message(message: str) -> str:
    if len(message) <= _MAX_ERROR_MESSAGE:
        return message
    return message[:_MAX_ERROR_MESSAGE] + "...[truncated]"


def _worker_kind(obj: Any) -> str:
    if inspect.isasyncgenfunction(obj):
        return "async_generator_function"
    if inspect.iscoroutinefunction(obj):
        return "async_function"
    if inspect.isclass(obj):
        return "class"
    if inspect.ismethod(obj):
        return "method"
    if inspect.isfunction(obj):
        return "function"
    if inspect.isbuiltin(obj):
        return "builtin"
    return "callable" if callable(obj) else "other"


def _wants_worker_context(fn: Any) -> bool:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    parameter = signature.parameters.get("_ctx")
    if parameter is None:
        return False
    return parameter.kind is not inspect.Parameter.POSITIONAL_ONLY


class _WorkerContext:
    """Context object injected only when a target callable declares ``_ctx``."""

    __slots__ = ("_call", "_cancel_event")

    def __init__(self, call: _WorkerCall, cancel_event: threading.Event) -> None:
        self._call = call
        self._cancel_event = cancel_event

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise _WorkerCancelled

    def report_progress(
        self, fraction: float | None = None, message: str = "", detail: Any = None
    ) -> None:
        self._call.emit_progress(fraction, message, detail)

    def report_result(self, detail: Any) -> None:
        self._call.emit_chunk(detail)


class _WorkerCall:
    __slots__ = (
        "arguments",
        "cancel_event",
        "cancelled",
        "module",
        "peer",
        "qualname",
        "remaining_seconds",
        "request_id",
        "sequence",
        "source_id",
        "terminal_sent",
        "tool_id",
    )

    def __init__(
        self,
        peer: _WorkerPeer,
        request_id: str,
        module: str,
        qualname: str | None,
        arguments: dict[str, Any],
        tool_id: str | None,
        source_id: str | None,
        remaining_seconds: float | None,
    ) -> None:
        self.peer = peer
        self.request_id = request_id
        self.module = module
        self.qualname = qualname
        self.arguments = arguments
        self.tool_id = tool_id
        self.source_id = source_id
        self.remaining_seconds = remaining_seconds
        self.cancel_event = threading.Event()
        self.cancelled = False
        self.sequence = 0
        self.terminal_sent = False

    def _next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence

    def emit_progress(self, fraction: float | None, message: str, detail: Any) -> None:
        if fraction is not None:
            if type(fraction) is bool or type(fraction) not in (int, float):
                raise EnvironmentValueError(
                    "progress fraction must be a finite number",
                    path="$.progress.fraction",
                )
            fraction = float(fraction)
            if not math.isfinite(fraction):
                raise EnvironmentValueError(
                    "progress fraction must be finite", path="$.progress.fraction"
                )
        if type(message) is not str:
            raise EnvironmentValueError(
                "progress message must be a string", path="$.progress.message"
            )
        normalized_detail = normalize_json_value(detail, path="$.progress.detail")
        payload = {
            "sequence": self._next_sequence(),
            "fraction": fraction,
            "message": message,
            "detail": normalized_detail,
        }
        self.peer.send_reply("progress", self.request_id, payload)

    def emit_chunk(self, detail: Any) -> None:
        normalized_detail = normalize_json_value(detail, path="$.chunk.detail")
        payload = {"sequence": self._next_sequence(), "detail": normalized_detail}
        self.peer.send_reply("chunk", self.request_id, payload)


class _WorkerPeer:
    """Main-loop and call-runner state for one target worker process."""

    def __init__(self, channel: FrameChannel, generation: str) -> None:
        self.channel = channel
        self.generation = generation
        self._send_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._cond = threading.Condition(self._state_lock)
        self._outstanding: set[str] = set()
        self._queue: deque[_WorkerCall] = deque()
        self._active: _WorkerCall | None = None
        self._stop = False
        self._call_thread: threading.Thread | None = None
        self._discovery_module: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._instances: dict[tuple[str, str], Any] = {}

    def send_message(self, message: dict[str, Any]) -> None:
        with self._send_lock:
            self.channel.send_message(message)

    def send_reply(
        self, mtype: str, request_id: str | None, payload: dict[str, Any]
    ) -> None:
        self.send_message({"type": mtype, "request_id": request_id, "payload": payload})

    def send_error(
        self,
        request_id: str | None,
        code: str,
        message: str,
        *,
        path: str | None = None,
        exception_type: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "code": code,
            "message": _truncate_message(message),
            "path": path,
        }
        if exception_type is not None:
            payload["exception_type"] = exception_type
        self.send_reply("error", request_id, payload)

    def send_result(self, request_id: str, value: Any) -> None:
        try:
            normalized = normalize_json_value(value, path="$")
        except EnvironmentValueError as exc:
            self.send_error(
                request_id,
                "invalid_value",
                str(exc),
                path=exc.path,
            )
            return
        try:
            self.send_reply("result", request_id, {"value": normalized})
        except EnvironmentValueError as exc:
            self.send_error(
                request_id,
                "invalid_value",
                str(exc),
                path=exc.path,
            )
        except EnvironmentProtocolError as exc:
            if "exceeds maximum" in str(exc) or "zero-length" in str(exc):
                self.send_error(
                    request_id,
                    "invalid_value",
                    "result exceeds the frame size limit",
                    path="$",
                )
                return
            raise

    def _finish_cancelled(self, call: _WorkerCall) -> None:
        if call.terminal_sent:
            return
        call.terminal_sent = True
        self.send_reply("cancelled", call.request_id, {})

    def _finish_error(
        self,
        call: _WorkerCall,
        code: str,
        message: str,
        *,
        path: str | None = None,
        exception_type: str | None = None,
    ) -> None:
        if call.terminal_sent:
            return
        call.terminal_sent = True
        self.send_error(
            call.request_id,
            code,
            message,
            path=path,
            exception_type=exception_type,
        )

    def _finish_result(self, call: _WorkerCall, value: Any) -> None:
        if call.terminal_sent:
            return
        call.terminal_sent = True
        self.send_result(call.request_id, value)

    def _hello_payload(self) -> dict[str, Any]:
        version = (
            f"{sys.version_info.major}.{sys.version_info.minor}."
            f"{sys.version_info.micro}"
        )
        return {
            "protocol": PROTOCOL_VERSION,
            "python_version": version,
            "prefix": sys.prefix,
            "generation": self.generation,
            "capabilities": list(WORKER_CAPABILITIES),
        }

    def run(self) -> None:
        self.send_reply("hello", None, self._hello_payload())
        self._call_thread = threading.Thread(
            target=self._call_loop, daemon=True, name="tr-env-worker-call"
        )
        self._call_thread.start()
        try:
            self._read_loop()
        finally:
            with self._cond:
                self._stop = True
                if self._active is not None:
                    self._active.cancel_event.set()
                for call in self._queue:
                    call.cancelled = True
                self._cond.notify_all()
            self.channel.close()

    def _read_loop(self) -> None:
        while True:
            message = self.channel.recv_message()
            mtype = message["type"]
            request_id = message["request_id"]
            payload = message["payload"]
            if mtype == "discover":
                self._handle_discover(request_id, payload)
            elif mtype == "call":
                self._handle_call(request_id, payload)
            elif mtype == "cancel":
                self._handle_cancel(request_id, payload)
            elif mtype == "shutdown":
                if self._handle_shutdown(request_id, payload):
                    return
            else:
                self.send_error(
                    request_id,
                    "invalid_request",
                    f"unknown request type: {mtype!r}",
                )

    def _id_in_use_locked(self, request_id: str) -> bool:
        if request_id in self._outstanding:
            return True
        if self._active is not None and self._active.request_id == request_id:
            return True
        return any(call.request_id == request_id for call in self._queue)

    def _load_discovery_module(self) -> Any:
        if self._discovery_module is not None:
            return self._discovery_module
        path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "_environment_discovery.py",
        )
        if not os.path.isfile(path):
            raise _DiscoveryUnavailable(f"discovery module not found: {path}")
        spec = importlib.util.spec_from_file_location(
            "_toolregistry_environment_discovery", path
        )
        if spec is None or spec.loader is None:
            raise _DiscoveryUnavailable(f"cannot load discovery module: {path}")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except BaseException as exc:
            raise _DiscoveryUnavailable(
                f"failed to load discovery module: {type(exc).__name__}: {exc}"
            ) from exc
        if not callable(getattr(module, "discover", None)):
            raise _DiscoveryUnavailable(
                "discovery module does not expose discover(payload)"
            )
        self._discovery_module = module
        return module

    def _handle_discover(self, request_id: str, payload: dict[str, Any]) -> None:
        with self._cond:
            if self._id_in_use_locked(request_id):
                self.send_error(
                    request_id,
                    "invalid_request",
                    f"duplicate request_id: {request_id!r}",
                )
                return
            self._outstanding.add(request_id)
        try:
            self._process_discover(request_id, payload)
        finally:
            with self._cond:
                self._outstanding.discard(request_id)

    def _process_discover(self, request_id: str, payload: dict[str, Any]) -> None:
        try:
            module = self._load_discovery_module()
        except _DiscoveryUnavailable as exc:
            self.send_error(request_id, "discovery_unavailable", str(exc))
            return
        try:
            result = module.discover(payload)
        except BaseException as exc:
            self.send_error(
                request_id,
                "discovery_error",
                f"{type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )
            return
        if type(result) is not dict:
            self.send_error(
                request_id,
                "discovery_error",
                "discover() must return a dict, got " + type(result).__name__,
            )
            return
        self.send_result(request_id, result)

    def _handle_call(self, request_id: str, payload: dict[str, Any]) -> None:
        parsed, error, path = _parse_call_request(payload)
        if parsed is None:
            self.send_error(
                request_id,
                "invalid_request",
                error or "invalid call payload",
                path=path,
            )
            return
        with self._cond:
            if self._id_in_use_locked(request_id):
                self.send_error(
                    request_id,
                    "invalid_request",
                    f"duplicate request_id: {request_id!r}",
                )
                return
            if self._stop:
                self.send_error(request_id, "shutting_down", "worker is stopping")
                return
            self._outstanding.add(request_id)
            call = _WorkerCall(
                self,
                request_id,
                parsed["module"],
                parsed["qualname"],
                parsed["arguments"],
                parsed["tool_id"],
                parsed["source_id"],
                parsed["remaining_seconds"],
            )
            self._queue.append(call)
            self._cond.notify_all()

    def _handle_cancel(self, request_id: str, payload: dict[str, Any]) -> None:
        target = payload.get("target")
        if type(target) is not str or not target or set(payload) != {"target"}:
            self.send_error(
                request_id,
                "invalid_request",
                "cancel payload must be {'target': request_id}",
            )
            return
        with self._cond:
            found = False
            if self._active is not None and self._active.request_id == target:
                self._active.cancel_event.set()
                found = True
            for call in self._queue:
                if call.request_id == target:
                    call.cancelled = True
                    found = True
            if found:
                self._cond.notify_all()

    def _handle_shutdown(self, request_id: str, payload: dict[str, Any]) -> bool:
        if payload:
            self.send_error(
                request_id,
                "invalid_request",
                "shutdown payload must be empty",
            )
            return False
        with self._cond:
            if self._id_in_use_locked(request_id):
                self.send_error(
                    request_id,
                    "invalid_request",
                    f"duplicate request_id: {request_id!r}",
                )
                return False
            self._outstanding.add(request_id)
        self.send_result(request_id, None)
        return True

    def _call_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._stop:
                    self._cond.wait()
                if not self._queue:
                    return
                call = self._queue.popleft()
                if self._stop:
                    call.cancelled = True
            if call.cancelled:
                try:
                    self._finish_cancelled(call)
                except BaseException:
                    pass
                self._release_call(call)
                continue
            with self._cond:
                self._active = call
            try:
                self._execute_call(call)
            except BaseException as exc:
                self._report_runner_failure(call, exc)
            finally:
                self._release_call(call)

    def _release_call(self, call: _WorkerCall) -> None:
        with self._cond:
            if self._active is call:
                self._active = None
            self._outstanding.discard(call.request_id)
            self._cond.notify_all()

    def _report_runner_failure(self, call: _WorkerCall, exc: BaseException) -> None:
        try:
            self._finish_error(
                call,
                "exception",
                f"{type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )
        except BaseException:
            pass

    def _execute_call(self, call: _WorkerCall) -> None:
        if call.cancel_event.is_set():
            self._finish_cancelled(call)
            return
        try:
            module = importlib.import_module(call.module)
        except BaseException as exc:
            self._finish_error(
                call,
                "import_error",
                f"{type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )
            return
        try:
            fn = _resolve_callable(module, call.module, call.qualname, self._instances)
        except LookupError as exc:
            self._finish_error(call, "callable_not_found", str(exc))
            return
        except _InstanceError as exc:
            self._finish_error(
                call,
                "instance_error",
                str(exc),
                exception_type=exc.exception_type,
            )
            return
        if not callable(fn):
            self._finish_error(
                call,
                "callable_not_found",
                f"target is not callable: {call.module}.{call.qualname or ''}",
            )
            return
        kwargs = dict(call.arguments)
        if "_ctx" not in kwargs and _wants_worker_context(fn):
            kwargs["_ctx"] = _WorkerContext(call, call.cancel_event)
        try:
            result = fn(**kwargs)
            if inspect.isawaitable(result):
                result = self._run_awaitable(result)
            self._finish_result(call, result)
        except _WorkerCancelled:
            self._finish_cancelled(call)
        except EnvironmentValueError as exc:
            self._finish_error(call, "invalid_value", str(exc), path=exc.path)
        except EnvironmentProtocolError:
            raise
        except BaseException as exc:
            if call.cancel_event.is_set() and isinstance(exc, asyncio.CancelledError):
                self._finish_cancelled(call)
                return
            self._finish_error(
                call,
                "exception",
                f"{type(exc).__name__}: {exc}",
                exception_type=type(exc).__name__,
            )

    def _run_awaitable(self, awaitable: Any) -> Any:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
        return self._loop.run_until_complete(awaitable)


def _is_instance_method(owner: type, name: str) -> bool:
    try:
        raw = inspect.getattr_static(owner, name)
    except AttributeError:
        return False
    if isinstance(raw, (staticmethod, classmethod)):
        return False
    return inspect.isfunction(raw) or inspect.ismethoddescriptor(raw)


def _bound_instance_method(
    owner: type,
    name: str,
    module_name: str,
    owner_qualname: str,
    instances: dict[tuple[str, str], Any],
) -> Any:
    key = (module_name, owner_qualname)
    instance = instances.get(key)
    if instance is None:
        try:
            instance = owner()
        except BaseException as exc:
            raise _InstanceError(
                f"failed to instantiate {owner_qualname}: {type(exc).__name__}: {exc}",
                type(exc).__name__,
            ) from exc
        instances[key] = instance
    return getattr(instance, name)


def _resolve_callable(
    module: Any,
    module_name: str,
    qualname: str | None,
    instances: dict[tuple[str, str], Any],
) -> Any:
    if not qualname:
        return module
    parts = qualname.split(".")
    if not all(parts):
        raise LookupError(f"invalid qualname: {qualname!r}")
    owner: Any = module
    for part in parts[:-1]:
        if not hasattr(owner, part):
            raise LookupError(f"callable not found: {module_name}.{qualname}")
        owner = getattr(owner, part)
    name = parts[-1]
    if not hasattr(owner, name):
        raise LookupError(f"callable not found: {module_name}.{qualname}")
    if inspect.isclass(owner) and _is_instance_method(owner, name):
        return _bound_instance_method(
            owner, name, module_name, ".".join(parts[:-1]), instances
        )
    return getattr(owner, name)


def _parse_call_request(
    payload: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    allowed = {
        "tool_id",
        "source_id",
        "module",
        "qualname",
        "arguments",
        "remaining_seconds",
    }
    unknown = set(payload) - allowed
    if unknown:
        return None, f"unknown call payload keys: {sorted(unknown)}", None
    module = payload.get("module")
    if type(module) is not str or not module:
        return None, "call payload requires non-empty module", "$.module"
    qualname = payload.get("qualname")
    if qualname is not None and type(qualname) is not str:
        return None, "qualname must be a string or null", "$.qualname"
    arguments = payload.get("arguments")
    if type(arguments) is not dict:
        return None, "arguments must be an object", "$.arguments"
    for key in ("tool_id", "source_id"):
        value = payload.get(key)
        if value is not None and type(value) is not str:
            return None, f"{key} must be a string or null", f"$.{key}"
    remaining = payload.get("remaining_seconds")
    if remaining is not None:
        if type(remaining) is bool or type(remaining) not in (int, float):
            return (
                None,
                "remaining_seconds must be a number or null",
                ("$.remaining_seconds"),
            )
        remaining = float(remaining)
        if not math.isfinite(remaining) or remaining < 0:
            return (
                None,
                "remaining_seconds must be finite and nonnegative",
                ("$.remaining_seconds"),
            )
    return (
        {
            "module": module,
            "qualname": qualname,
            "arguments": arguments,
            "tool_id": payload.get("tool_id"),
            "source_id": payload.get("source_id"),
            "remaining_seconds": remaining,
        },
        None,
        None,
    )


def _bootstrap_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="toolregistry-environment-worker")
    parser.add_argument("--fd", type=int, required=True)
    parser.add_argument("--generation", required=True)
    args = parser.parse_args(argv)
    sock = socket.socket(fileno=args.fd)
    channel = FrameChannel(sock)
    peer = _WorkerPeer(channel, args.generation)
    try:
        peer.run()
    except EnvironmentProtocolError as exc:
        sys.stderr.write(f"environment worker protocol error: {exc}\n")
        sys.stderr.flush()
        raise SystemExit(2) from None
    except BaseException as exc:
        sys.stderr.write(
            f"environment worker fatal error: {type(exc).__name__}: {exc}\n"
        )
        sys.stderr.flush()
        raise SystemExit(1) from None


if __name__ == "__main__":
    _bootstrap_main()
    raise SystemExit(0)


# ---------------------------------------------------------------------------
# Host-side client (imported only inside the toolregistry package)
# ---------------------------------------------------------------------------

from ._protocol import ExecutionHandle  # noqa: E402
from ._types import (  # noqa: E402
    CancelledError,
    ExecutionContext,
    HandleStatus,
    ProgressReport,
)

_UNSET = object()


class _SkipType:
    pass


_SKIP = _SkipType()


def _validate_call_fields(
    module: Any,
    qualname: Any,
    arguments: Any,
    queue_timeout: Any,
    execution_timeout: Any,
) -> dict[str, Any]:
    if type(module) is not str or not module:
        raise ValueError("module must be a non-empty string")
    if qualname is not None and type(qualname) is not str:
        raise ValueError("qualname must be a string or None")
    if type(arguments) is not dict:
        raise EnvironmentValueError("arguments must be an object", path="$")
    normalized = normalize_json_value(arguments, path="$")
    if queue_timeout is not None and queue_timeout <= 0:
        raise ValueError("queue_timeout must be positive")
    if execution_timeout is not None and execution_timeout <= 0:
        raise ValueError("execution_timeout must be positive")
    return normalized


def _validate_target_text(name: str, value: Any) -> None:
    if type(value) is not str or not value:
        raise ValueError(f"EnvironmentTarget.{name} must be a non-empty string")


@dataclass(frozen=True)
class EnvironmentTarget:
    """Immutable environment-bound tool snapshot passed from Server/registration.

    ``interpreter`` must be absolute and is never resolved, preserving venv
    symlink paths. ``schema`` is validated and deep-copied as a JSON value.
    """

    environment_id: str
    generation_id: str
    interpreter: str
    source_id: str
    module: str
    qualname: str | None
    schema: dict[str, Any]
    tool_id: str

    def __post_init__(self) -> None:
        for name in ("environment_id", "generation_id", "source_id", "module"):
            _validate_target_text(name, getattr(self, name))
        _validate_target_text("tool_id", self.tool_id)
        if type(self.interpreter) is not str or not os.path.isabs(self.interpreter):
            raise ValueError(
                "EnvironmentTarget.interpreter must be an absolute path "
                "(venv symlinks preserved)"
            )
        if self.qualname is not None and type(self.qualname) is not str:
            raise ValueError("EnvironmentTarget.qualname must be a string or None")
        if type(self.schema) is not dict:
            raise ValueError("EnvironmentTarget.schema must be a dict")
        snapshot = normalize_json_value(self.schema, path="$.schema")
        object.__setattr__(self, "schema", snapshot)


class _ProgressFuture(Future):
    """Future allocating an ExecutionContext only when progress is used."""

    def __init__(self) -> None:
        super().__init__()
        self._ctx: ExecutionContext | None = None
        self._deadline_token = 0

    @property
    def _progress_context(self) -> ExecutionContext:
        ctx = self._ctx
        if ctx is None:
            with self._condition:
                ctx = self._ctx
                if ctx is None:
                    ctx = self._ctx = ExecutionContext()
        return ctx

    def _emit(self, report: ProgressReport) -> None:
        self._progress_context._emit(report)


class _EnvironmentCallState:
    __slots__ = (
        "abort_reason",
        "arguments",
        "cancel_grace_token",
        "cancel_requested",
        "deadline_expired",
        "dispatched",
        "execution_id",
        "execution_timeout",
        "execution_token",
        "finalized",
        "future",
        "last_sequence",
        "module",
        "qualname",
        "queue_timeout",
        "request_id",
        "source_id",
        "submitted",
        "tool_id",
    )

    def __init__(
        self,
        *,
        request_id: str,
        execution_id: str,
        module: str,
        qualname: str | None,
        arguments: dict[str, Any],
        tool_id: str | None,
        source_id: str | None,
        queue_timeout: float | None,
        execution_timeout: float | None,
        submitted: float | None = None,
    ) -> None:
        self.request_id = request_id
        self.execution_id = execution_id
        self.module = module
        self.qualname = qualname
        self.arguments = arguments
        self.tool_id = tool_id
        self.source_id = source_id
        self.queue_timeout = queue_timeout
        self.execution_timeout = execution_timeout
        self.submitted = submitted if submitted is not None else time.monotonic()
        self.future = _ProgressFuture()
        self.dispatched = False
        self.finalized = False
        self.cancel_requested = False
        self.deadline_expired = False
        self.abort_reason: BaseException | None = None
        self.execution_token = 0
        self.cancel_grace_token = 0
        self.last_sequence = 0


class _TailBuffer:
    """Bounded byte tail for a drained stdout/stderr stream."""

    def __init__(self, limit: int = _TAIL_LIMIT) -> None:
        self._limit = limit
        self._data = bytearray()
        self._lock = threading.Lock()
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        with self._lock:
            self._data.extend(chunk)
            if len(self._data) > self._limit:
                del self._data[: len(self._data) - self._limit]
                self.truncated = True

    def text(self) -> str:
        with self._lock:
            return bytes(self._data).decode("utf-8", errors="replace")


def _drain_pipe(stream: Any, tail: _TailBuffer) -> None:
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            tail.append(chunk)
    except (OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _parse_error_payload(payload: dict[str, Any]) -> EnvironmentCallError:
    allowed = {"code", "message", "path", "exception_type"}
    unknown = set(payload) - allowed
    if unknown:
        raise EnvironmentProtocolError(f"unknown error payload keys: {sorted(unknown)}")
    code = payload.get("code")
    message = payload.get("message")
    path = payload.get("path")
    exception_type = payload.get("exception_type")
    if type(code) is not str or not code:
        raise EnvironmentProtocolError("error payload requires non-empty code")
    if type(message) is not str:
        raise EnvironmentProtocolError("error payload requires string message")
    if path is not None and type(path) is not str:
        raise EnvironmentProtocolError("error payload path must be string or null")
    if exception_type is not None and type(exception_type) is not str:
        raise EnvironmentProtocolError(
            "error payload exception_type must be string or null"
        )
    return EnvironmentCallError(code, message, path=path, exception_type=exception_type)


def _version_matches(actual: str, expected: str) -> bool:
    if actual == expected:
        return True
    if expected.count(".") == 1 and actual.startswith(expected + "."):
        return True
    return False


def _normalize_prefix(prefix: str) -> str:
    return os.path.normpath(prefix)


class EnvironmentExecutionHandle(ExecutionHandle):
    """Host-side ExecutionHandle for one target-environment call."""

    def __init__(
        self,
        future: _ProgressFuture,
        execution_id: str,
        timeout: float | None,
        worker: EnvironmentWorker,
        state: _EnvironmentCallState,
    ) -> None:
        self._future = future
        self._exec_id = execution_id
        self._timeout = timeout
        self._worker = worker
        self._state = state

    @property
    def execution_id(self) -> str:
        return self._exec_id

    def cancel(self) -> bool:
        return self._worker._cancel_state(self._state)

    def _hard_cancel(self) -> bool:
        return self.cancel()

    def status(self) -> HandleStatus:
        future = self._future
        if future.cancelled():
            return HandleStatus.CANCELLED
        if future.running():
            return HandleStatus.RUNNING
        if future.done():
            exc = future.exception(timeout=0)
            if isinstance(exc, CancelledError):
                return HandleStatus.CANCELLED
            if exc is not None:
                return HandleStatus.FAILED
            return HandleStatus.COMPLETED
        return HandleStatus.PENDING

    def _translate_error(self, exc: BaseException) -> BaseException:
        if isinstance(exc, _FutureCancelledError):
            return CancelledError("Execution was cancelled")
        return exc

    def result(self, timeout: float | None = None) -> Any:
        effective = timeout if timeout is not None else self._timeout
        try:
            return self._future.result(timeout=effective)
        except FuturesTimeoutError as exc:
            raise TimeoutError(str(exc)) from exc
        except _FutureCancelledError as exc:
            raise CancelledError("Execution was cancelled") from exc
        except BaseException as exc:
            translated = self._translate_error(exc)
            if translated is not exc:
                raise translated from exc
            raise

    async def result_async(self, timeout: float | None = None) -> Any:
        effective = timeout if timeout is not None else self._timeout
        fut = asyncio.wrap_future(self._future)
        fut.add_done_callback(_consume_async_exception)
        try:
            if effective is not None:
                return await asyncio.wait_for(asyncio.shield(fut), effective)
            return await asyncio.shield(fut)
        except (asyncio.TimeoutError, FuturesTimeoutError) as exc:
            raise TimeoutError(str(exc)) from exc
        except _FutureCancelledError as exc:
            raise CancelledError("Execution was cancelled") from exc

    def on_progress(self, callback):
        return self._future._progress_context._add_progress_listener(callback)


def _consume_async_exception(future: asyncio.Future) -> None:
    if not future.cancelled():
        future.exception()


class EnvironmentWorker:
    """Supervises one target-interpreter bootstrap process over framed IPC."""

    def __init__(
        self,
        interpreter: str,
        *,
        generation_id: str,
        bootstrap_path: str | None = None,
        expected_prefix: str | None = None,
        expected_python_version: str | None = None,
        required_capabilities: Any = DEFAULT_REQUIRED_CAPABILITIES,
        handshake_timeout: float = 10.0,
        cancel_grace: float = 1.0,
        shutdown_grace: float = 1.0,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if type(interpreter) is not str or not os.path.isabs(interpreter):
            raise ValueError("interpreter must be an absolute path")
        if type(generation_id) is not str or not generation_id:
            raise ValueError("generation_id must be a non-empty string")
        if handshake_timeout <= 0 or cancel_grace < 0 or shutdown_grace < 0:
            raise ValueError("timeouts must be positive or nonnegative")
        self.interpreter = interpreter
        self.generation_id = generation_id
        self.bootstrap_path = os.path.abspath(bootstrap_path or __file__)
        self.expected_prefix = expected_prefix
        self.expected_python_version = expected_python_version
        self.required_capabilities = frozenset(required_capabilities)
        self.handshake_timeout = handshake_timeout
        self.cancel_grace = cancel_grace
        self.shutdown_grace = shutdown_grace
        self.max_frame_bytes = max_frame_bytes

        self._start_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._cond = threading.Condition(self._state_lock)
        self._send_lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._channel: FrameChannel | None = None
        self._hello: dict[str, Any] | None = None
        self._capabilities: frozenset[str] = frozenset()
        self._started = False
        self._idle_since: float | None = time.monotonic()
        self._closed = False
        self._closed_lifecycle = False
        self._broken = False
        self._shutting_down = False
        self._lost_detail = ""
        self._stdout_tail = _TailBuffer()
        self._stderr_tail = _TailBuffer()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._reader_thread: threading.Thread | None = None
        self._reader_error: BaseException | None = None

        self._pending: dict[str, _EnvironmentCallState] = {}
        self._queue: deque[_EnvironmentCallState] = deque()
        self._active: _EnvironmentCallState | None = None
        self._discover_pending: dict[str, Future] = {}
        self._finalized_ids: set[str] = set()
        self._finalized_order: deque[str] = deque()
        self._dispatch_thread: threading.Thread | None = None
        self._dispatch_stop = False

        self._deadline_heap: list[tuple[float, int, Any, str]] = []
        self._deadline_seq = 0
        self._deadline_cond = threading.Condition(self._state_lock)
        self._deadline_thread: threading.Thread | None = None
        self._deadline_stop = False

        self._shutdown_id: str | None = None
        self._shutdown_event: threading.Event | None = None

    # -- properties ---------------------------------------------------------

    @property
    def hello(self) -> dict[str, Any] | None:
        value = self._hello
        if value is None:
            return None
        copied = dict(value)
        copied["capabilities"] = list(value.get("capabilities", ()))
        return copied

    @property
    def started(self) -> bool:
        return self._started

    @property
    def alive(self) -> bool:
        with self._state_lock:
            if self._closed or self._broken or not self._started:
                return False
            process = self._process
            return process is not None and process.poll() is None

    def is_usable(self) -> bool:
        """Return whether this worker can accept new work (lazily startable)."""
        with self._state_lock:
            if self._closed or self._broken:
                return False
            if self._process is None:
                return True
            return self._process.poll() is None

    def has_active_work(self) -> bool:
        """Return whether this worker has queued, active or discovery work."""
        with self._state_lock:
            return (
                self._active is not None
                or bool(self._pending)
                or bool(self._discover_pending)
            )

    def is_idle(self) -> bool:
        """Return whether this worker is usable and has no leased work."""
        with self._state_lock:
            if self._closed or self._broken:
                return False
            return (
                self._active is None
                and not self._pending
                and not self._discover_pending
            )

    @property
    def idle_since(self) -> float | None:
        """Monotonic time when the worker last became idle (``None`` if busy)."""
        with self._state_lock:
            return self._idle_since

    def _mark_busy_locked(self) -> None:
        self._idle_since = None

    def _refresh_idle_locked(self) -> None:
        if self._active is None and not self._pending and not self._discover_pending:
            if self._idle_since is None:
                self._idle_since = time.monotonic()
        else:
            self._idle_since = None

    def _is_only_active(self, state: _EnvironmentCallState) -> bool:
        with self._state_lock:
            return (
                self._active is state
                and not state.finalized
                and len(self._pending) == 1
                and not self._queue
            )

    @property
    def lost_detail(self) -> str:
        """Diagnostic detail of the failure that broke this worker, if any."""
        with self._state_lock:
            return self._lost_detail

    def diagnostics(self) -> str:
        """Return exit code and bounded stdout/stderr tails for diagnostics."""
        return self._diagnostics()

    @property
    def stderr_tail(self) -> str:
        return self._stderr_tail.text()

    @property
    def stdout_tail(self) -> str:
        return self._stdout_tail.text()

    # -- launch and handshake ----------------------------------------------

    def __enter__(self) -> EnvironmentWorker:
        """Start the worker and verify its handshake; returns ``self``."""
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """Close the worker and clean up its process and threads."""
        self.close(wait=True)

    def start(self) -> dict[str, Any]:
        """Launch the worker and verify hello against launch expectations."""
        if self._hello is not None:
            return self.hello or {}
        with self._start_lock:
            if self._hello is not None:
                return self.hello or {}
            if self._closed:
                raise RuntimeError("Environment worker is closed")
            if self._broken:
                raise EnvironmentWorkerLost(
                    f"Environment worker is not running: {self._lost_detail}"
                )
            self._start_locked()
            return self.hello or {}

    def _ensure_started(self) -> None:
        if self._hello is not None:
            return
        self.start()

    def _start_locked(self) -> None:
        parent_sock, child_sock = socket.socketpair()
        child_fd = child_sock.fileno()
        argv = [
            self.interpreter,
            "-I",
            self.bootstrap_path,
            "--fd",
            str(child_fd),
            "--generation",
            self.generation_id,
        ]
        stdout_tail = _TailBuffer()
        stderr_tail = _TailBuffer()
        stdout_thread: threading.Thread | None = None
        stderr_thread: threading.Thread | None = None
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=(child_fd,),
                close_fds=True,
            )
        except BaseException as exc:
            child_sock.close()
            parent_sock.close()
            raise EnvironmentHandshakeError(
                f"failed to launch interpreter {self.interpreter!r}: {exc}"
            ) from exc
        child_sock.close()
        stdout_thread = threading.Thread(
            target=_drain_pipe,
            args=(process.stdout, stdout_tail),
            daemon=True,
            name="tr-env-stdout",
        )
        stderr_thread = threading.Thread(
            target=_drain_pipe,
            args=(process.stderr, stderr_tail),
            daemon=True,
            name="tr-env-stderr",
        )
        stdout_thread.start()
        stderr_thread.start()
        channel = FrameChannel(parent_sock, max_frame_bytes=self.max_frame_bytes)
        payload: dict[str, Any] | None = None
        try:
            parent_sock.settimeout(self.handshake_timeout)
            message = channel.recv_message()
            payload = self._verify_hello(message)
            parent_sock.settimeout(None)
            assert payload is not None
        except BaseException as exc:
            self._fail_launch(
                process,
                parent_sock,
                channel,
                stdout_thread,
                stderr_thread,
                stdout_tail,
                stderr_tail,
                exc,
            )
        with self._state_lock:
            if self._closed or self._broken:
                # Closed concurrently while launching.
                with self._send_lock:
                    channel.close()
                self._terminate_process(process)
                raise EnvironmentWorkerLost("Environment worker closed during start")
            self._process = process
            self._sock = parent_sock
            self._channel = channel
            self._hello = payload
            self._capabilities = frozenset(payload["capabilities"])
            self._stdout_tail = stdout_tail
            self._stderr_tail = stderr_tail
            self._stdout_thread = stdout_thread
            self._stderr_thread = stderr_thread
            self._started = True
            if self._idle_since is None and not self._pending:
                self._idle_since = time.monotonic()
        reader = threading.Thread(
            target=self._reader_loop, daemon=True, name="tr-env-reader"
        )
        self._reader_thread = reader
        reader.start()

    def _fail_launch(
        self,
        process: subprocess.Popen[bytes],
        sock: socket.socket,
        channel: FrameChannel,
        stdout_thread: threading.Thread,
        stderr_thread: threading.Thread,
        stdout_tail: _TailBuffer,
        stderr_tail: _TailBuffer,
        exc: BaseException,
    ) -> NoReturn:
        self._terminate_process(process)
        try:
            sock.close()
        except OSError:
            pass
        channel.close()
        stdout_thread.join(timeout=0.5)
        stderr_thread.join(timeout=0.5)
        diagnostics = self._format_diagnostics(process, stdout_tail, stderr_tail)
        if isinstance(exc, EnvironmentHandshakeError):
            error = EnvironmentHandshakeError(f"{exc}; {diagnostics}")
        elif isinstance(exc, TimeoutError):
            error = EnvironmentHandshakeError(
                f"handshake timed out after {self.handshake_timeout}s; {diagnostics}"
            )
        elif isinstance(exc, EOFError):
            error = EnvironmentHandshakeError(
                f"worker exited before handshake; {diagnostics}"
            )
        elif isinstance(exc, EnvironmentProtocolError):
            error = EnvironmentHandshakeError(
                f"invalid hello frame: {exc}; {diagnostics}"
            )
        else:
            error = EnvironmentHandshakeError(
                f"handshake failed: {type(exc).__name__}: {exc}; {diagnostics}"
            )
        if isinstance(exc, EnvironmentHandshakeError):
            raise error from None
        raise error from exc

    def _verify_hello(self, message: dict[str, Any]) -> dict[str, Any]:
        if message["type"] != "hello":
            raise EnvironmentHandshakeError(
                f"expected hello frame, got {message['type']!r}"
            )
        payload = message["payload"]
        required = {
            "protocol",
            "python_version",
            "prefix",
            "generation",
            "capabilities",
        }
        if set(payload) != required:
            raise EnvironmentHandshakeError(
                "hello payload keys mismatch: expected "
                f"{sorted(required)}, got {sorted(payload)}"
            )
        protocol = payload.get("protocol")
        if type(protocol) is not int or protocol != PROTOCOL_VERSION:
            raise EnvironmentHandshakeError(
                f"protocol mismatch: expected {PROTOCOL_VERSION}, got {protocol!r}"
            )
        python_version = payload.get("python_version")
        if type(python_version) is not str or not python_version:
            raise EnvironmentHandshakeError("hello python_version must be a string")
        if self.expected_python_version is not None and not _version_matches(
            python_version, self.expected_python_version
        ):
            raise EnvironmentHandshakeError(
                f"python version mismatch: expected "
                f"{self.expected_python_version!r}, got {python_version!r}"
            )
        prefix = payload.get("prefix")
        if type(prefix) is not str or not os.path.isabs(prefix):
            raise EnvironmentHandshakeError(
                f"hello prefix must be an absolute path, got {prefix!r}"
            )
        if self.expected_prefix is not None and _normalize_prefix(
            prefix
        ) != _normalize_prefix(self.expected_prefix):
            raise EnvironmentHandshakeError(
                f"prefix mismatch: expected {self.expected_prefix!r}, got {prefix!r}"
            )
        generation = payload.get("generation")
        if generation != self.generation_id:
            raise EnvironmentHandshakeError(
                f"generation mismatch: expected {self.generation_id!r}, "
                f"got {generation!r}"
            )
        capabilities = payload.get("capabilities")
        if type(capabilities) is not list or any(
            type(item) is not str or not item for item in capabilities
        ):
            raise EnvironmentHandshakeError(
                "hello capabilities must be a list of non-empty strings"
            )
        if len(set(capabilities)) != len(capabilities):
            raise EnvironmentHandshakeError(
                f"hello capabilities contain duplicates: {capabilities!r}"
            )
        advertised = set(capabilities)
        missing = sorted(self.required_capabilities - advertised)
        if missing:
            raise EnvironmentHandshakeError(
                f"missing required capabilities: {missing}; "
                f"advertised: {sorted(advertised)}"
            )
        return dict(payload)

    def _terminate_process(self, process: subprocess.Popen[bytes] | None) -> None:
        if process is None:
            return
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass

    def _format_diagnostics(
        self,
        process: subprocess.Popen[bytes] | None,
        stdout_tail: _TailBuffer,
        stderr_tail: _TailBuffer,
    ) -> str:
        code = process.poll() if process is not None else None
        stderr_text = stderr_tail.text()
        stdout_text = stdout_tail.text()
        return (
            f"exit code {code!r}; stderr={stderr_text[-2000:]!r}; "
            f"stdout={stdout_text[-500:]!r}"
        )

    def _diagnostics(self) -> str:
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
        if process is not None and process.poll() is not None:
            for thread in (self._stderr_thread, self._stdout_thread):
                if thread is not None and thread is not threading.current_thread():
                    thread.join(timeout=0.5)
        return self._format_diagnostics(process, self._stdout_tail, self._stderr_tail)

    # -- discovery ----------------------------------------------------------

    def discover(
        self, payload: dict[str, Any], *, timeout: float | None = None
    ) -> dict[str, Any]:
        """Forward a discovery payload unchanged to V2's target-side module."""
        if type(payload) is not dict:
            raise TypeError("discovery payload must be a dict")
        normalized = normalize_json_value(payload, path="$.payload")
        self._ensure_started()
        with self._state_lock:
            if self._closed or self._broken:
                raise EnvironmentWorkerLost(
                    f"Environment worker is not running: {self._lost_detail}"
                )
            if "discover" not in self._capabilities:
                raise EnvironmentHandshakeError(
                    "worker does not advertise required capability 'discover'; "
                    f"advertised: {sorted(self._capabilities)}"
                )
            request_id = uuid.uuid4().hex
            while request_id in self._pending or request_id in self._discover_pending:
                request_id = uuid.uuid4().hex
            future: Future = Future()
            self._discover_pending[request_id] = future
            self._mark_busy_locked()
        try:
            self._send_message(
                {
                    "type": "discover",
                    "request_id": request_id,
                    "payload": normalized,
                }
            )
        except BaseException as exc:
            with self._state_lock:
                self._discover_pending.pop(request_id, None)
                self._finalize_id_locked(request_id)
            self._mark_lost(
                f"failed to send discover frame: {type(exc).__name__}: {exc}",
                protocol_error=exc
                if isinstance(exc, EnvironmentProtocolError)
                else EnvironmentProtocolError(str(exc)),
            )
            raise
        try:
            return future.result(timeout=timeout)
        except FuturesTimeoutError:
            with self._state_lock:
                self._discover_pending.pop(request_id, None)
                self._finalize_id_locked(request_id)
            self._mark_lost(
                f"discover timed out after {timeout}s",
                protocol_error=EnvironmentProtocolError(
                    f"discover timed out after {timeout}s",
                    outcome_unknown=True,
                ),
            )
            raise TimeoutError(
                f"environment discover timed out after {timeout}s"
            ) from None

    # -- calls --------------------------------------------------------------

    def call(
        self,
        module: str,
        qualname: str | None,
        arguments: dict[str, Any],
        *,
        tool_id: str | None = None,
        source_id: str | None = None,
        execution_id: str | None = None,
        timeout: float | None = None,
        queue_timeout: float | None = None,
        execution_timeout: float | None = None,
        _submitted_at: float | None = None,
    ) -> EnvironmentExecutionHandle:
        """Submit one call; returns a host-side ExecutionHandle."""
        normalized = _validate_call_fields(
            module, qualname, arguments, queue_timeout, execution_timeout
        )
        self._ensure_started()
        request_id = execution_id or uuid.uuid4().hex
        if type(request_id) is not str or not request_id:
            raise ValueError("execution_id must be a non-empty string")
        state = _EnvironmentCallState(
            request_id=request_id,
            execution_id=request_id,
            module=module,
            qualname=qualname,
            arguments=normalized,
            tool_id=tool_id,
            source_id=source_id,
            queue_timeout=queue_timeout,
            execution_timeout=execution_timeout,
            submitted=_submitted_at,
        )
        self._enqueue_state(state)
        return EnvironmentExecutionHandle(
            state.future, request_id, timeout, self, state
        )

    def _enqueue_state(self, state: _EnvironmentCallState) -> None:
        request_id = state.request_id
        with self._state_lock:
            if self._closed:
                raise RuntimeError("Environment worker is closed")
            if self._broken:
                raise EnvironmentWorkerLost(
                    f"Environment worker is not running: {self._lost_detail}"
                )
            if self._request_id_in_use_locked(request_id):
                raise ValueError(f"duplicate environment request_id: {request_id!r}")
            if len(self._pending) >= _MAX_PENDING:
                raise EnvironmentQueueFull("Environment worker queue is full")
            self._pending[request_id] = state
            self._queue.append(state)
            self._mark_busy_locked()
            if self._dispatch_thread is None:
                thread = threading.Thread(
                    target=self._dispatch_loop,
                    daemon=True,
                    name="tr-env-dispatch",
                )
                self._dispatch_thread = thread
                thread.start()
            self._cond.notify_all()

    def _request_id_in_use_locked(self, request_id: str) -> bool:
        return (
            request_id in self._pending
            or request_id in self._discover_pending
            or request_id == self._shutdown_id
        )

    def _send_message(self, message: dict[str, Any]) -> None:
        channel = self._channel
        if channel is None:
            raise EnvironmentProtocolError("worker channel is not connected")
        with self._send_lock:
            channel.send_message(message)

    def _finalize_id_locked(self, request_id: str) -> None:
        if request_id in self._finalized_ids:
            return
        self._finalized_ids.add(request_id)
        self._finalized_order.append(request_id)
        if len(self._finalized_order) > _FINALIZED_ID_LIMIT:
            old = self._finalized_order.popleft()
            self._finalized_ids.discard(old)

    def _finalize_state_locked(
        self,
        state: _EnvironmentCallState,
        *,
        result: Any = _UNSET,
        exception: BaseException | None = None,
    ) -> None:
        if state.finalized:
            return
        state.finalized = True
        state.execution_token = 0
        state.cancel_grace_token = 0
        if self._active is state:
            self._active = None
        self._pending.pop(state.request_id, None)
        self._finalize_id_locked(state.request_id)
        self._refresh_idle_locked()
        future = state.future
        if not future.done():
            if exception is not None:
                if not future.cancelled():
                    future.set_exception(exception)
            elif result is not _UNSET:
                future.set_result(result)
        self._cond.notify_all()

    def _schedule_deadline_locked(
        self, state: _EnvironmentCallState, seconds: float, kind: str
    ) -> int:
        self._deadline_seq += 1
        token = self._deadline_seq
        if kind == "execution":
            state.execution_token = token
        else:
            state.cancel_grace_token = token
        heapq.heappush(
            self._deadline_heap,
            (time.monotonic() + seconds, token, state, kind),
        )
        self._deadline_cond.notify()
        if self._deadline_thread is None:
            thread = threading.Thread(
                target=self._deadline_loop, daemon=True, name="tr-env-deadline"
            )
            self._deadline_thread = thread
            thread.start()
        return token

    def _dispatch_loop(self) -> None:
        while True:
            state = self._dequeue_for_dispatch()
            if state is None:
                return
            if isinstance(state, _SkipType):
                continue
            if not self._send_call_frame(state):
                return
            with self._cond:
                while not state.finalized and not self._dispatch_stop:
                    self._cond.wait()

    def _dequeue_for_dispatch(
        self,
    ) -> _EnvironmentCallState | _SkipType | None:
        with self._cond:
            while not self._queue and not self._dispatch_stop and not self._closed:
                self._cond.wait()
            if not self._queue:
                return None
            state = self._queue.popleft()
            if self._prepare_state_locked(state):
                return state
            return _SKIP

    def _prepare_state_locked(self, state: _EnvironmentCallState) -> bool:
        if state.finalized:
            return False
        if self._broken:
            self._finalize_state_locked(
                state,
                exception=EnvironmentWorkerLost(
                    f"Environment worker lost before dispatch: {self._lost_detail}"
                ),
            )
            return False
        if not state.future.set_running_or_notify_cancel():
            self._finalize_state_locked(state)
            return False
        if (
            state.queue_timeout is not None
            and time.monotonic() - state.submitted >= state.queue_timeout
        ):
            self._finalize_state_locked(
                state,
                exception=TimeoutError("Environment queue deadline exceeded"),
            )
            return False
        state.dispatched = True
        self._active = state
        if state.execution_timeout is not None:
            self._schedule_deadline_locked(state, state.execution_timeout, "execution")
        return True

    def _send_call_frame(self, state: _EnvironmentCallState) -> bool:
        try:
            self._send_message(
                {
                    "type": "call",
                    "request_id": state.request_id,
                    "payload": self._call_payload(state),
                }
            )
        except BaseException as exc:
            self._mark_lost(
                f"failed to send call frame: {type(exc).__name__}: {exc}",
                protocol_error=exc
                if isinstance(exc, EnvironmentProtocolError)
                else EnvironmentProtocolError(str(exc)),
            )
            return False
        return True

    def _call_payload(self, state: _EnvironmentCallState) -> dict[str, Any]:
        remaining = (
            float(state.execution_timeout)
            if state.execution_timeout is not None
            else None
        )
        payload: dict[str, Any] = {
            "module": state.module,
            "qualname": state.qualname,
            "arguments": state.arguments,
            "remaining_seconds": remaining,
        }
        if state.tool_id is not None:
            payload["tool_id"] = state.tool_id
        if state.source_id is not None:
            payload["source_id"] = state.source_id
        return payload

    def _cancel_state(self, state: _EnvironmentCallState) -> bool:
        send_cancel = False
        with self._state_lock:
            if state.finalized:
                return False
            if not state.dispatched:
                if not state.future.cancel():
                    return False
                try:
                    self._queue.remove(state)
                except ValueError:
                    pass
                self._finalize_state_locked(state)
                return True
            if state.cancel_requested:
                return False
            state.cancel_requested = True
            self._schedule_deadline_locked(state, self.cancel_grace, "grace")
            send_cancel = True
        if send_cancel:
            self._send_cancel_frame(state.request_id)
        return True

    def _send_cancel_frame(self, target: str) -> None:
        request_id = uuid.uuid4().hex
        while request_id in self._pending or request_id in self._discover_pending:
            request_id = uuid.uuid4().hex
        try:
            self._send_message(
                {
                    "type": "cancel",
                    "request_id": request_id,
                    "payload": {"target": target},
                }
            )
        except BaseException as exc:
            self._mark_lost(
                f"failed to send cancel frame: {type(exc).__name__}: {exc}",
                protocol_error=exc
                if isinstance(exc, EnvironmentProtocolError)
                else EnvironmentProtocolError(str(exc)),
            )

    def _deadline_loop(self) -> None:
        while True:
            action: tuple[str, _EnvironmentCallState, BaseException | None] | None = (
                None
            )
            with self._state_lock:
                if self._deadline_stop:
                    return
                action = self._next_deadline_action_locked()
                if action is None:
                    wait_for = self._next_deadline_wait_locked()
                    if wait_for is None:
                        self._deadline_cond.wait()
                    else:
                        self._deadline_cond.wait(max(0.0, wait_for))
                    continue
            self._run_deadline_action(action)

    def _next_deadline_action_locked(
        self,
    ) -> tuple[str, _EnvironmentCallState, BaseException | None] | None:
        heap = self._deadline_heap
        now = time.monotonic()
        while heap:
            deadline, token, state, kind = heap[0]
            valid = (
                state.execution_token == token
                if kind == "execution"
                else state.cancel_grace_token == token
            )
            if not valid or state.finalized:
                heapq.heappop(heap)
                continue
            if deadline > now:
                return None
            heapq.heappop(heap)
            if kind == "execution":
                state.execution_token = 0
                state.deadline_expired = True
                state.abort_reason = TimeoutError(
                    "Environment execution deadline exceeded"
                )
                state.cancel_requested = True
                self._schedule_deadline_locked(state, self.cancel_grace, "grace")
                return ("cancel", state, None)
            state.cancel_grace_token = 0
            reason = state.abort_reason
            if reason is None:
                reason = EnvironmentUnknownOutcome(
                    "Environment execution did not stop within "
                    f"{self.cancel_grace}s after cancellation; outcome unknown"
                )
                state.abort_reason = reason
            return ("retire", state, reason)
        return None

    def _next_deadline_wait_locked(self) -> float | None:
        heap = self._deadline_heap
        if not heap:
            return None
        return heap[0][0] - time.monotonic()

    def _run_deadline_action(
        self, action: tuple[str, _EnvironmentCallState, BaseException | None]
    ) -> None:
        kind, state, reason = action
        if kind == "cancel":
            self._send_cancel_frame(state.request_id)
            return
        self._mark_lost(
            "cancellation grace expired",
            abort_reason=reason,
        )

    def _reader_loop(self) -> None:
        channel = self._channel
        if channel is None:
            return
        try:
            while True:
                message = channel.recv_message()
                self._handle_message(message)
        except EOFError:
            if not self._shutting_down:
                self._mark_lost(
                    f"worker exited before terminal reply; {self._diagnostics()}"
                )
        except EnvironmentProtocolError as exc:
            if not self._shutting_down:
                self._mark_lost(
                    f"protocol failure: {exc}",
                    protocol_error=exc,
                )
        except BaseException as exc:
            if not self._shutting_down:
                self._mark_lost(
                    f"reader failure: {type(exc).__name__}: {exc}",
                    protocol_error=EnvironmentProtocolError(str(exc)),
                )

    def _handle_message(self, message: dict[str, Any]) -> None:
        mtype = message["type"]
        request_id = message["request_id"]
        payload = message["payload"]
        if mtype == "hello":
            raise EnvironmentProtocolError("unexpected hello frame after handshake")
        if mtype in ("progress", "chunk"):
            self._handle_event_message(mtype, request_id, payload)
        elif mtype in ("result", "error", "cancelled"):
            self._handle_terminal_message(mtype, request_id, payload)
        else:
            raise EnvironmentProtocolError(f"unknown reply type: {mtype!r}")

    def _handle_event_message(
        self, mtype: str, request_id: str, payload: dict[str, Any]
    ) -> None:
        with self._state_lock:
            state = self._event_state_locked(mtype, request_id)
            if state is None:
                return
            sequence, report = self._parse_event_locked(
                mtype, request_id, payload, state
            )
            state.last_sequence = sequence
            future = state.future
        future._emit(report)

    def _event_state_locked(
        self, mtype: str, request_id: str
    ) -> _EnvironmentCallState | None:
        if request_id in self._discover_pending:
            raise EnvironmentProtocolError(
                f"unexpected {mtype} reply for discovery request"
            )
        state = self._pending.get(request_id)
        if state is None:
            if request_id in self._finalized_ids:
                return None
            raise EnvironmentProtocolError(
                f"unknown request_id in {mtype} reply: {request_id!r}"
            )
        if state.finalized or not state.dispatched:
            raise EnvironmentProtocolError(
                f"unexpected {mtype} reply for undispatched request {request_id!r}"
            )
        return state

    def _parse_event_locked(
        self,
        mtype: str,
        request_id: str,
        payload: dict[str, Any],
        state: _EnvironmentCallState,
    ) -> tuple[int, ProgressReport]:
        sequence = payload.get("sequence")
        if (
            type(sequence) is not int
            or isinstance(sequence, bool)
            or sequence <= state.last_sequence
        ):
            raise EnvironmentProtocolError(
                f"non-monotonic or duplicate {mtype} sequence for "
                f"request {request_id!r}: {sequence!r}"
            )
        if mtype == "progress":
            return sequence, self._parse_progress_payload(payload)
        if set(payload) != {"sequence", "detail"}:
            raise EnvironmentProtocolError(
                "chunk payload must contain sequence and detail"
            )
        return sequence, ProgressReport(None, "", payload["detail"], "result")

    def _parse_progress_payload(self, payload: dict[str, Any]) -> ProgressReport:
        if set(payload) != {"sequence", "fraction", "message", "detail"}:
            raise EnvironmentProtocolError(
                "progress payload must contain sequence, fraction, message, detail"
            )
        fraction = payload["fraction"]
        if fraction is not None:
            if type(fraction) is bool or type(fraction) not in (int, float):
                raise EnvironmentProtocolError(
                    "progress fraction must be a number or null"
                )
            fraction = float(fraction)
            if not math.isfinite(fraction):
                raise EnvironmentProtocolError("progress fraction must be finite")
        message = payload["message"]
        if type(message) is not str:
            raise EnvironmentProtocolError("progress message must be a string")
        return ProgressReport(fraction, message, payload["detail"], "progress")

    def _handle_terminal_message(
        self, mtype: str, request_id: str, payload: dict[str, Any]
    ) -> None:
        with self._state_lock:
            if request_id == self._shutdown_id:
                self._handle_shutdown_reply_locked(mtype, payload)
                return
            discover_future = self._discover_pending.get(request_id)
            if discover_future is not None:
                self._handle_discover_reply_locked(
                    mtype, request_id, payload, discover_future
                )
                return
            state = self._pending.get(request_id)
            if state is None:
                if request_id in self._finalized_ids:
                    raise EnvironmentProtocolError(
                        f"duplicate terminal reply for request {request_id!r}"
                    )
                raise EnvironmentProtocolError(
                    f"unknown request_id in {mtype} reply: {request_id!r}"
                )
            if state.finalized:
                raise EnvironmentProtocolError(
                    f"duplicate terminal reply for request {request_id!r}"
                )
            self._finalize_call_terminal_locked(state, mtype, payload)

    def _handle_shutdown_reply_locked(
        self, mtype: str, payload: dict[str, Any]
    ) -> None:
        if mtype == "result":
            if set(payload) != {"value"} or payload["value"] is not None:
                raise EnvironmentProtocolError("malformed shutdown result payload")
        elif mtype == "error":
            _parse_error_payload(payload)
        else:
            raise EnvironmentProtocolError(
                "unexpected cancelled reply for shutdown request"
            )
        event = self._shutdown_event
        if event is not None:
            event.set()

    def _handle_discover_reply_locked(
        self,
        mtype: str,
        request_id: str,
        payload: dict[str, Any],
        future: Future,
    ) -> None:
        if mtype == "result":
            if set(payload) != {"value"} or type(payload["value"]) is not dict:
                raise EnvironmentProtocolError(
                    "malformed discover result: expected object value"
                )
            outcome: tuple[Any, BaseException | None] = (payload["value"], None)
        elif mtype == "error":
            outcome = (None, _parse_error_payload(payload))
        else:
            raise EnvironmentProtocolError(
                "unexpected cancelled reply for discover request"
            )
        self._discover_pending.pop(request_id, None)
        self._finalize_id_locked(request_id)
        self._refresh_idle_locked()
        if not future.done():
            value, error = outcome
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(value)

    def _finalize_call_terminal_locked(
        self, state: _EnvironmentCallState, mtype: str, payload: dict[str, Any]
    ) -> None:
        abort_reason = state.abort_reason
        if mtype == "result":
            if set(payload) != {"value"}:
                raise EnvironmentProtocolError(
                    "result payload must contain exactly value"
                )
            if abort_reason is not None:
                self._finalize_state_locked(state, exception=abort_reason)
            else:
                self._finalize_state_locked(state, result=payload["value"])
            return
        if mtype == "error":
            error = _parse_error_payload(payload)
            self._finalize_state_locked(
                state, exception=abort_reason if abort_reason is not None else error
            )
            return
        if payload:
            raise EnvironmentProtocolError("cancelled payload must be empty")
        if abort_reason is not None:
            self._finalize_state_locked(state, exception=abort_reason)
        else:
            self._finalize_state_locked(
                state, exception=CancelledError("Execution was cancelled")
            )

    def _mark_lost(
        self,
        detail: str,
        *,
        protocol_error: EnvironmentProtocolError | None = None,
        abort_reason: BaseException | None = None,
    ) -> None:
        with self._state_lock:
            if self._broken:
                return
            self._broken = True
            self._lost_detail = detail
            self._fail_outstanding_locked(
                detail, protocol_error=protocol_error, abort_reason=abort_reason
            )
            self._dispatch_stop = True
            self._deadline_stop = True
            self._cond.notify_all()
            self._deadline_cond.notify_all()
            process = self._process
            sock = self._sock
            channel = self._channel
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if channel is not None:
            channel.close()

    def _fail_outstanding_locked(
        self,
        detail: str,
        *,
        protocol_error: EnvironmentProtocolError | None,
        abort_reason: BaseException | None,
    ) -> None:
        active = self._active
        if active is not None and not active.finalized:
            exc = active.abort_reason or abort_reason
            if exc is None:
                if protocol_error is not None:
                    protocol_error.outcome_unknown = True
                    exc = protocol_error
                else:
                    exc = EnvironmentUnknownOutcome(
                        f"Environment worker lost after dispatch; "
                        f"outcome unknown: {detail}"
                    )
            self._finalize_state_locked(active, exception=exc)
        unsent_exc = EnvironmentWorkerLost(
            f"Environment worker lost before dispatch: {detail}"
        )
        for state in list(self._pending.values()):
            if state.finalized:
                continue
            if state.dispatched:
                exc = state.abort_reason or EnvironmentUnknownOutcome(
                    f"Environment worker lost after dispatch; outcome unknown: {detail}"
                )
            else:
                exc = unsent_exc
            self._finalize_state_locked(state, exception=exc)
        for request_id, future in list(self._discover_pending.items()):
            self._discover_pending.pop(request_id, None)
            self._finalize_id_locked(request_id)
            if not future.done():
                future.set_exception(
                    EnvironmentWorkerLost(
                        f"Environment worker lost during discovery: {detail}"
                    )
                )
        self._queue.clear()

    # -- shutdown -----------------------------------------------------------

    def close(self, wait: bool = True) -> None:
        """Stop accepting work; drain (wait=True) or retire (wait=False)."""
        with self._state_lock:
            if self._closed_lifecycle:
                if wait:
                    self._finish_waiting_threads_from_another_thread()
                return
            self._closed = True
            if not wait:
                self._start_nonblocking_shutdown_locked()
                return
            self._cond.notify_all()
        self._wait_for_dispatcher()
        self._send_shutdown_and_wait()
        self._close_resources()
        with self._state_lock:
            self._closed_lifecycle = True

    def _finish_waiting_threads_from_another_thread(self) -> None:
        for thread in (
            self._dispatch_thread,
            self._deadline_thread,
            self._reader_thread,
        ):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)

    def _start_nonblocking_shutdown_locked(self) -> None:
        self._shutting_down = True
        self._dispatch_stop = True
        self._deadline_stop = True
        detail = "environment worker shutdown"
        active = self._active
        if active is not None and not active.finalized:
            self._finalize_state_locked(
                active,
                exception=EnvironmentUnknownOutcome(
                    "Environment worker shut down while call was running; "
                    "outcome unknown"
                ),
            )
        for state in list(self._pending.values()):
            self._finalize_state_locked(
                state,
                exception=EnvironmentWorkerLost(
                    f"Environment worker shut down before dispatch: {detail}"
                ),
            )
        for request_id, future in list(self._discover_pending.items()):
            self._discover_pending.pop(request_id, None)
            self._finalize_id_locked(request_id)
            if not future.done():
                future.set_exception(
                    EnvironmentWorkerLost(
                        "Environment worker shut down during discovery"
                    )
                )
        self._queue.clear()
        self._cond.notify_all()
        self._deadline_cond.notify_all()
        process = self._process
        sock = self._sock
        channel = self._channel
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if channel is not None:
            channel.close()
        threading.Thread(
            target=self._background_cleanup,
            args=(process,),
            daemon=True,
            name="tr-env-cleanup",
        ).start()

    def _background_cleanup(self, process: subprocess.Popen[bytes] | None) -> None:
        try:
            self._finish_waiting_threads_from_another_thread()
            if process is not None:
                try:
                    process.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                        process.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
        finally:
            with self._state_lock:
                self._closed_lifecycle = True

    def _wait_for_dispatcher(self) -> None:
        thread = self._dispatch_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    def _send_shutdown_and_wait(self) -> None:
        with self._state_lock:
            process = self._process
            broken = self._broken
            if (
                process is None
                or broken
                or process.poll() is not None
                or self._channel is None
            ):
                return
            request_id = uuid.uuid4().hex
            while request_id in self._pending or request_id in self._discover_pending:
                request_id = uuid.uuid4().hex
            self._shutdown_id = request_id
            self._shutdown_event = threading.Event()
            self._shutting_down = True
            event = self._shutdown_event
        try:
            self._send_message(
                {"type": "shutdown", "request_id": request_id, "payload": {}}
            )
        except BaseException:
            pass
        event.wait(self.shutdown_grace)
        if process.poll() is None:
            try:
                process.wait(timeout=self.shutdown_grace)
            except subprocess.TimeoutExpired:
                try:
                    process.terminate()
                    process.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        process.kill()
                        process.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        pass

    def _close_resources(self) -> None:
        with self._state_lock:
            self._shutting_down = True
            self._broken = True
            process = self._process
            sock = self._sock
            channel = self._channel
            self._fail_outstanding_locked(
                "environment worker closed", protocol_error=None, abort_reason=None
            )
            self._dispatch_stop = True
            self._deadline_stop = True
            self._cond.notify_all()
            self._deadline_cond.notify_all()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if channel is not None:
            channel.close()
        for thread in (self._reader_thread, self._deadline_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)
        self._terminate_process(process)
        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)


class _WorkerSlot:
    """One reserved worker capacity unit in an :class:`EnvironmentWorkerBudget`."""

    __slots__ = ("_budget", "environment_id", "_released")

    def __init__(self, budget: EnvironmentWorkerBudget, environment_id: str) -> None:
        self._budget = budget
        self.environment_id = environment_id
        self._released = False

    @property
    def released(self) -> bool:
        with self._budget._condition:
            return self._released

    def release(self) -> bool:
        """Release this slot once; repeated calls are idempotent."""
        return self._budget._release_slot(self)


class EnvironmentWorkerBudget:
    """Shared global and per-environment worker capacity accounting.

    A slot is reserved before a worker is created and released when the worker
    is closed, evicted, replaced or retired. Global and per-environment caps are
    checked atomically under one lock. When capacity is exhausted, registered
    groups are asked to evict idle unleased workers (preserving active calls
    and affinity-bound state) before admission waits or rejects.
    """

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_MAX_ENVIRONMENT_WORKERS,
        max_workers_per_environment: int | None = None,
    ) -> None:
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        if max_workers_per_environment is None:
            max_workers_per_environment = max_workers
        if (
            type(max_workers_per_environment) is not int
            or max_workers_per_environment < 1
        ):
            raise ValueError(
                "max_workers_per_environment must be a positive integer or None"
            )
        self._max_workers = max_workers
        self._max_workers_per_environment = max_workers_per_environment
        self._condition = threading.Condition()
        self._used_total = 0
        self._used_by_environment: dict[str, int] = {}
        self._groups: list[EnvironmentWorkerGroup] = []

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def max_workers_per_environment(self) -> int:
        return self._max_workers_per_environment

    @property
    def used_workers(self) -> int:
        with self._condition:
            return self._used_total

    def used_workers_for_environment(self, environment_id: str) -> int:
        with self._condition:
            return self._used_by_environment.get(environment_id, 0)

    def snapshot(self) -> dict[str, Any]:
        """Return a point-in-time accounting snapshot for diagnostics/tests."""
        with self._condition:
            return {
                "max_workers": self._max_workers,
                "max_workers_per_environment": self._max_workers_per_environment,
                "used_workers": self._used_total,
                "by_environment": dict(self._used_by_environment),
            }

    def register_group(self, group: EnvironmentWorkerGroup) -> None:
        with self._condition:
            if not any(existing is group for existing in self._groups):
                self._groups.append(group)

    def unregister_group(self, group: EnvironmentWorkerGroup) -> None:
        with self._condition:
            self._groups = [g for g in self._groups if g is not group]

    def try_acquire(self, environment_id: str) -> _WorkerSlot | None:
        """Reserve capacity without evicting, waiting or blocking."""
        with self._condition:
            return self._reserve_locked(environment_id)

    def _reserve_locked(self, environment_id: str) -> _WorkerSlot | None:
        if self._used_total >= self._max_workers:
            return None
        used_env = self._used_by_environment.get(environment_id, 0)
        if used_env >= self._max_workers_per_environment:
            return None
        self._used_total += 1
        self._used_by_environment[environment_id] = used_env + 1
        return _WorkerSlot(self, environment_id)

    def _capacity_message(self, environment_id: str) -> str:
        return (
            "Environment worker capacity exhausted: "
            f"global {self.used_workers}/{self._max_workers}, "
            f"environment {environment_id!r} "
            f"{self.used_workers_for_environment(environment_id)}/"
            f"{self._max_workers_per_environment}"
        )

    def _eviction_order_locked(
        self, environment_id: str, requester: EnvironmentWorkerGroup | None
    ) -> list[EnvironmentWorkerGroup]:
        groups = list(self._groups)
        if requester is not None and not any(g is requester for g in groups):
            groups.append(requester)
        env_capped = (
            self._used_by_environment.get(environment_id, 0)
            >= self._max_workers_per_environment
        )
        ordered: list[EnvironmentWorkerGroup] = []
        if requester is not None:
            ordered.append(requester)
        for group in groups:
            if group is requester or group.environment_id != environment_id:
                continue
            ordered.append(group)
        if not env_capped:
            for group in groups:
                if group is requester or group.environment_id == environment_id:
                    continue
                ordered.append(group)
        return ordered

    def _release_slot(self, slot: _WorkerSlot) -> bool:
        with self._condition:
            if slot._released:
                return False
            slot._released = True
            if self._used_total > 0:
                self._used_total -= 1
            environment_id = slot.environment_id
            remaining = self._used_by_environment.get(environment_id, 0) - 1
            if remaining <= 0:
                self._used_by_environment.pop(environment_id, None)
            else:
                self._used_by_environment[environment_id] = remaining
            self._condition.notify_all()
            return True

    def acquire(
        self,
        environment_id: str,
        *,
        requester: EnvironmentWorkerGroup | None = None,
        timeout: float = 0.0,
    ) -> _WorkerSlot:
        """Reserve one slot, evicting idle workers and optionally waiting.

        ``timeout == 0`` rejects immediately with :class:`EnvironmentQueueFull`
        after one eviction pass. A positive timeout waits up to that many
        seconds for capacity and raises :class:`TimeoutError` when it expires.
        """
        if (
            type(timeout) is bool
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("timeout must be a nonnegative finite number")
        deadline = time.monotonic() + float(timeout) if timeout > 0 else None
        while True:
            slot = self._try_acquire_with_eviction(environment_id, requester)
            if slot is not None:
                return slot
            if deadline is None:
                raise EnvironmentQueueFull(self._capacity_message(environment_id))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    "Environment queue deadline exceeded waiting for worker capacity"
                )
            with self._condition:
                slot = self._reserve_locked(environment_id)
                if slot is not None:
                    return slot
                self._condition.wait(min(remaining, _BUDGET_POLL_INTERVAL))

    def _try_acquire_with_eviction(
        self,
        environment_id: str,
        requester: EnvironmentWorkerGroup | None,
    ) -> _WorkerSlot | None:
        while True:
            with self._condition:
                slot = self._reserve_locked(environment_id)
                if slot is not None:
                    return slot
                candidates = self._eviction_order_locked(environment_id, requester)
            if not any(group._evict_one_idle_for_budget() for group in candidates):
                return None


@dataclass(frozen=True)
class _EnvironmentSubmit:
    module: str
    qualname: str | None
    arguments: dict[str, Any]
    tool_id: str | None
    source_id: str | None
    execution_id: str | None
    timeout: float | None
    queue_timeout: float | None
    execution_timeout: float | None
    submitted: float


class EnvironmentWorkerGroup:
    """Lazy worker group pinned to one environment generation.

    The group owns a local pool (``max_workers``), bounded elastic detached
    workers (``max_detached_workers``) and optional time-based idle eviction
    (``idle_lease``). All worker processes are accounted against a shared
    :class:`EnvironmentWorkerBudget`; worker processes start only when a call
    is admitted.
    """

    def __init__(
        self,
        environment_id: str,
        generation_id: str,
        interpreter: str,
        *,
        max_workers: int = 1,
        max_detached_workers: int = 0,
        expected_prefix: str | None = None,
        expected_python_version: str | None = None,
        required_capabilities: Any = DEFAULT_REQUIRED_CAPABILITIES,
        handshake_timeout: float = 10.0,
        cancel_grace: float = 1.0,
        shutdown_grace: float = 1.0,
        bootstrap_path: str | None = None,
        idle_lease: float | None = None,
        budget: EnvironmentWorkerBudget | None = None,
    ) -> None:
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be positive")
        if type(max_detached_workers) is not int or max_detached_workers < 0:
            raise ValueError("max_detached_workers must be nonnegative")
        if type(environment_id) is not str or not environment_id:
            raise ValueError("environment_id must be a non-empty string")
        if type(generation_id) is not str or not generation_id:
            raise ValueError("generation_id must be a non-empty string")
        if type(interpreter) is not str or not os.path.isabs(interpreter):
            raise ValueError("interpreter must be an absolute path")
        if idle_lease is not None and (
            type(idle_lease) is bool
            or not isinstance(idle_lease, (int, float))
            or not math.isfinite(idle_lease)
            or idle_lease <= 0
        ):
            raise ValueError("idle_lease must be a positive finite number or None")
        self.environment_id = environment_id
        self.generation_id = generation_id
        self.interpreter = interpreter
        self._max_workers = max_workers
        self._max_detached_workers = max_detached_workers
        self._idle_lease = float(idle_lease) if idle_lease is not None else None
        self._worker_kwargs: dict[str, Any] = {
            "bootstrap_path": bootstrap_path,
            "expected_prefix": expected_prefix,
            "expected_python_version": expected_python_version,
            "required_capabilities": required_capabilities,
            "handshake_timeout": handshake_timeout,
            "cancel_grace": cancel_grace,
            "shutdown_grace": shutdown_grace,
        }
        if budget is None:
            standalone_cap = max_workers + max_detached_workers
            budget = EnvironmentWorkerBudget(
                max_workers=standalone_cap,
                max_workers_per_environment=standalone_cap,
            )
        self._budget = budget
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._workers: list[EnvironmentWorker] = []
        self._detached: set[EnvironmentWorker] = set()
        self._affinities: dict[str, EnvironmentWorker] = {}
        self._lost_affinities: set[str] = set()
        self._slots: dict[EnvironmentWorker, _WorkerSlot] = {}
        self._next = 0
        self._creating = 0
        self._creating_detached = 0
        self._epoch = 0
        self._removed = False
        self._sweeper_epoch = 0
        self._sweeper_thread: threading.Thread | None = None
        self._budget_registered = False
        self._ensure_registered_locked()

    @property
    def idle_lease(self) -> float | None:
        """Seconds an idle, affinity-free worker stays warm (``None`` disables)."""
        return self._idle_lease

    @property
    def budget(self) -> EnvironmentWorkerBudget:
        """The shared worker capacity budget this group accounts against."""
        return self._budget

    @property
    def worker_count(self) -> int:
        with self._lock:
            return len(self._workers)

    @property
    def detached_worker_count(self) -> int:
        with self._lock:
            return len(self._detached)

    @property
    def idle_worker_count(self) -> int:
        with self._lock:
            return sum(1 for worker in self._workers if worker.is_idle())

    def _mark_removed(self) -> None:
        with self._lock:
            self._removed = True
            self._epoch += 1
            self._cond.notify_all()

    def _ensure_registered_locked(self) -> None:
        if not self._budget_registered:
            self._budget.register_group(self)
            self._budget_registered = True

    def _check_submission_epoch_locked(self, epoch: int) -> None:
        if self._removed:
            raise EnvironmentWorkerLost("Environment worker group has been removed")
        if self._epoch != epoch:
            raise EnvironmentWorkerLost(
                "Environment worker group shut down during submission"
            )

    def _new_worker(self) -> EnvironmentWorker:
        return EnvironmentWorker(
            self.interpreter,
            generation_id=self.generation_id,
            **self._worker_kwargs,
        )

    def _invalidate_affinities_locked(self, worker: EnvironmentWorker) -> None:
        for key, bound in list(self._affinities.items()):
            if bound is worker:
                self._affinities.pop(key)
                self._lost_affinities.add(key)

    def _bind_affinity_locked(
        self, worker: EnvironmentWorker, affinity: str | None
    ) -> EnvironmentWorker:
        if affinity is not None:
            if affinity in self._lost_affinities:
                raise EnvironmentAffinityLost(
                    f"affinity {affinity!r} was invalidated by worker loss"
                )
            self._affinities[affinity] = worker
        return worker

    def _remove_worker_from_pool_locked(self, worker: EnvironmentWorker) -> None:
        try:
            self._workers.remove(worker)
        except ValueError:
            return
        if self._workers:
            self._next = self._next % len(self._workers)
        else:
            self._next = 0

    def _pick_round_robin_locked(self) -> EnvironmentWorker:
        index = self._next % len(self._workers)
        worker = self._workers[index]
        self._next = (index + 1) % len(self._workers)
        return worker

    def _pick_usable_locked(
        self, usable: list[EnvironmentWorker], affinity: str | None
    ) -> EnvironmentWorker:
        worker = usable[self._next % len(usable)]
        self._next += 1
        return self._bind_affinity_locked(worker, affinity)

    def _plan_pool_locked(self, affinity: str | None) -> tuple[str, Any]:
        """Decide reuse, wait or creation for the next pool submission."""
        if len(self._workers) >= self._max_workers:
            worker = self._pick_round_robin_locked()
            if worker.is_usable():
                return "use", self._bind_affinity_locked(worker, affinity)
            self._remove_worker_from_pool_locked(worker)
            self._invalidate_affinities_locked(worker)
            slot = self._slots.pop(worker, None)
            self._creating += 1
            has_existing = any(w.is_usable() for w in self._workers)
            retired = [(worker, slot)] if slot is not None else []
            return "create", (retired, has_existing)
        if self._creating > 0:
            usable = [worker for worker in self._workers if worker.is_usable()]
            if not usable:
                return "wait", None
            return "use", self._pick_usable_locked(usable, affinity)
        has_existing = any(worker.is_usable() for worker in self._workers)
        self._creating += 1
        return "create", ([], has_existing)

    def _release_creation_slot(self) -> None:
        with self._lock:
            if self._creating > 0:
                self._creating -= 1
            self._cond.notify_all()

    def _fallback_to_existing_locked(
        self, spec: _EnvironmentSubmit, affinity: str | None
    ) -> EnvironmentExecutionHandle | None:
        """Reuse an existing pool worker when growth capacity is unavailable."""
        if self._creating > 0:
            self._creating -= 1
        try:
            usable = [worker for worker in self._workers if worker.is_usable()]
            if not usable:
                return None
            worker = self._pick_usable_locked(usable, affinity)
            return self._call_worker_locked(worker, spec)
        finally:
            self._cond.notify_all()

    def _dispose_worker(
        self, worker: EnvironmentWorker, slot: _WorkerSlot | None
    ) -> None:
        try:
            worker.close(wait=False)
        finally:
            if slot is not None:
                slot.release()

    def _dispose_retired(self, retired: list[tuple[Any, Any]]) -> None:
        for worker, slot in retired:
            self._dispose_worker(worker, slot)

    def _acquire_capacity(self, deadline: float | None) -> _WorkerSlot:
        try:
            return self._budget.acquire(
                self.environment_id, requester=self, timeout=0.0
            )
        except EnvironmentQueueFull:
            if deadline is None:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Environment queue deadline exceeded") from None
            return self._budget.acquire(
                self.environment_id, requester=self, timeout=remaining
            )

    def _call_worker_locked(
        self, worker: EnvironmentWorker, spec: _EnvironmentSubmit
    ) -> EnvironmentExecutionHandle:
        return worker.call(
            spec.module,
            spec.qualname,
            spec.arguments,
            tool_id=spec.tool_id,
            source_id=spec.source_id,
            execution_id=spec.execution_id,
            timeout=spec.timeout,
            queue_timeout=spec.queue_timeout,
            execution_timeout=spec.execution_timeout,
            _submitted_at=spec.submitted,
        )

    def _submit(
        self,
        *,
        module: str,
        qualname: str | None,
        arguments: dict[str, Any],
        tool_id: str | None = None,
        source_id: str | None = None,
        execution_id: str | None = None,
        timeout: float | None = None,
        queue_timeout: float | None = None,
        execution_timeout: float | None = None,
        detached: bool = False,
        detach_after: float | None = None,
        affinity: str | None = None,
    ) -> EnvironmentExecutionHandle:
        epoch = self._epoch
        if detach_after is not None and detach_after <= 0:
            raise ValueError("detach_after must be positive")
        if affinity is not None and (type(affinity) is not str or not affinity):
            raise ValueError("affinity must be a non-empty string")
        if affinity is not None and (detached or detach_after is not None):
            raise ValueError("affinity cannot be combined with detached execution")
        normalized = _validate_call_fields(
            module, qualname, arguments, queue_timeout, execution_timeout
        )
        spec = _EnvironmentSubmit(
            module=module,
            qualname=qualname,
            arguments=normalized,
            tool_id=tool_id,
            source_id=source_id,
            execution_id=execution_id,
            timeout=timeout,
            queue_timeout=queue_timeout,
            execution_timeout=execution_timeout,
            submitted=time.monotonic(),
        )
        if detached:
            return self._submit_detached(spec, epoch)
        handle = self._submit_pool(spec, affinity, epoch)
        if detach_after is not None:
            timer = threading.Timer(
                detach_after, self._detach_running, args=(handle._worker, handle)
            )
            timer.daemon = True
            handle._future.add_done_callback(lambda _: timer.cancel())
            timer.start()
        return handle

    def _submit_pool(
        self,
        spec: _EnvironmentSubmit,
        affinity: str | None,
        epoch: int,
    ) -> EnvironmentExecutionHandle:
        deadline = (
            None if spec.queue_timeout is None else spec.submitted + spec.queue_timeout
        )
        while True:
            action, payload = self._plan_pool_submit(spec, affinity, deadline, epoch)
            if action == "handle":
                return payload
            if action == "retry":
                continue
            retired, has_existing, epoch = payload
            handle = self._create_or_fallback(
                spec, affinity, deadline, retired, has_existing, epoch
            )
            if handle is not None:
                return handle

    def _plan_pool_submit(
        self,
        spec: _EnvironmentSubmit,
        affinity: str | None,
        deadline: float | None,
        epoch: int,
    ) -> tuple[str, Any]:
        with self._lock:
            self._ensure_registered_locked()
            self._check_submission_epoch_locked(epoch)
            action, payload = self._plan_affinity_or_pool_locked(affinity)
            if action == "use":
                return "handle", self._call_worker_locked(payload, spec)
            if action == "wait":
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("Environment queue deadline exceeded")
                self._cond.wait(remaining)
                return "retry", None
            retired, has_existing = payload
            return "create", (retired, has_existing, epoch)

    def _create_or_fallback(
        self,
        spec: _EnvironmentSubmit,
        affinity: str | None,
        deadline: float | None,
        retired: list[tuple[Any, Any]],
        has_existing: bool,
        epoch: int,
    ) -> EnvironmentExecutionHandle | None:
        self._dispose_retired(retired)
        if has_existing:
            slot = self._budget.try_acquire(self.environment_id)
            if slot is None:
                with self._lock:
                    return self._fallback_to_existing_locked(spec, affinity)
        else:
            try:
                slot = self._acquire_capacity(deadline)
            except BaseException:
                self._release_creation_slot()
                raise
        return self._finish_pool_creation(slot, epoch, affinity, spec)

    def _plan_affinity_or_pool_locked(self, affinity: str | None) -> tuple[str, Any]:
        if affinity is not None:
            if affinity in self._lost_affinities:
                raise EnvironmentAffinityLost(
                    f"affinity {affinity!r} was invalidated by worker loss"
                )
            bound = self._affinities.get(affinity)
            if bound is not None:
                if bound.is_usable():
                    return "use", bound
                self._affinities.pop(affinity, None)
                self._lost_affinities.add(affinity)
                raise EnvironmentAffinityLost(
                    f"affinity {affinity!r} was invalidated by worker loss"
                )
        return self._plan_pool_locked(affinity)

    def _finish_pool_creation(
        self,
        slot: _WorkerSlot,
        epoch: int,
        affinity: str | None,
        spec: _EnvironmentSubmit,
    ) -> EnvironmentExecutionHandle:
        error: BaseException | None = None
        with self._lock:
            if self._creating > 0:
                self._creating -= 1
            if self._epoch != epoch:
                error = EnvironmentWorkerLost(
                    "Environment worker group shut down during submission"
                )
            elif affinity is not None and affinity in self._lost_affinities:
                error = EnvironmentAffinityLost(
                    f"affinity {affinity!r} was invalidated by worker loss"
                )
            else:
                worker = self._new_worker()
                self._workers.append(worker)
                self._slots[worker] = slot
                if affinity is not None:
                    self._affinities[affinity] = worker
                self._next = len(self._workers) % self._max_workers
                self._ensure_sweeper_locked()
                self._cond.notify_all()
                return self._call_worker_locked(worker, spec)
            self._cond.notify_all()
        slot.release()
        raise error

    def _submit_detached(
        self, spec: _EnvironmentSubmit, epoch: int
    ) -> EnvironmentExecutionHandle:
        deadline = (
            None if spec.queue_timeout is None else spec.submitted + spec.queue_timeout
        )
        with self._lock:
            self._ensure_registered_locked()
            self._check_submission_epoch_locked(epoch)
            if (
                len(self._detached) + self._creating_detached
                >= self._max_detached_workers
            ):
                raise EnvironmentQueueFull("Detached worker capacity exhausted")
            self._creating_detached += 1
        try:
            slot = self._acquire_capacity(deadline)
        except BaseException:
            with self._lock:
                if self._creating_detached > 0:
                    self._creating_detached -= 1
                self._cond.notify_all()
            raise
        worker: EnvironmentWorker | None = None
        handle: EnvironmentExecutionHandle | None = None
        error: BaseException | None = None
        with self._lock:
            if self._creating_detached > 0:
                self._creating_detached -= 1
            if self._epoch != epoch:
                error = EnvironmentWorkerLost(
                    "Environment worker group shut down during submission"
                )
            else:
                worker = self._new_worker()
                self._detached.add(worker)
                self._slots[worker] = slot
                self._cond.notify_all()
                try:
                    handle = self._call_worker_locked(worker, spec)
                except BaseException as exc:
                    self._detached.discard(worker)
                    self._slots.pop(worker, None)
                    error = exc
            self._cond.notify_all()
        if error is not None:
            if worker is not None:
                self._dispose_worker(worker, slot)
            else:
                slot.release()
            raise error
        assert worker is not None and handle is not None
        self._retire_on_completion(worker, handle._future)
        return handle

    def _evict_one_idle_for_budget(self) -> bool:
        """Evict one idle/broken unleased worker, preserving active/affinity."""
        candidate: EnvironmentWorker | None = None
        with self._lock:
            if not self._workers:
                return False
            pinned = set(self._affinities.values())
            for worker in list(self._workers):
                if worker.has_active_work():
                    continue
                if worker.is_usable():
                    if worker in pinned or not worker.is_idle():
                        continue
                    candidate = worker
                    break
                candidate = worker
                break
            if candidate is None:
                return False
            self._remove_worker_from_pool_locked(candidate)
            slot = self._slots.pop(candidate, None)
            if not candidate.is_usable():
                self._invalidate_affinities_locked(candidate)
            self._cond.notify_all()
        self._dispose_worker(candidate, slot)
        return True

    def _collect_expired_idle_locked(
        self, now: float
    ) -> list[tuple[EnvironmentWorker, _WorkerSlot | None]]:
        lease = self._idle_lease
        if lease is None or not self._workers:
            return []
        pinned = set(self._affinities.values())
        kept: list[EnvironmentWorker] = []
        expired: list[tuple[EnvironmentWorker, _WorkerSlot | None]] = []
        for worker in self._workers:
            if worker in pinned or not worker.is_idle():
                kept.append(worker)
                continue
            idle_since = worker.idle_since
            if idle_since is not None and now - idle_since >= lease:
                expired.append((worker, self._slots.pop(worker, None)))
            else:
                kept.append(worker)
        if expired:
            self._workers = kept
            self._next = self._next % len(kept) if kept else 0
        return expired

    def _ensure_sweeper_locked(self) -> None:
        if self._idle_lease is None:
            return
        thread = self._sweeper_thread
        if thread is not None and thread.is_alive():
            return
        self._sweeper_epoch += 1
        epoch = self._sweeper_epoch
        thread = threading.Thread(
            target=self._idle_sweeper_loop,
            args=(epoch,),
            daemon=True,
            name="tr-env-idle",
        )
        self._sweeper_thread = thread
        thread.start()

    def _idle_sweeper_loop(self, epoch: int) -> None:
        lease = self._idle_lease
        if lease is None:
            return
        interval = max(0.005, min(lease / 2.0, 0.1))
        while True:
            with self._cond:
                if self._sweeper_epoch != epoch:
                    return
                if not self._workers:
                    return
                self._cond.wait(interval)
                if self._sweeper_epoch != epoch:
                    return
                expired = self._collect_expired_idle_locked(time.monotonic())
            for worker, slot in expired:
                self._dispose_worker(worker, slot)

    def _detach_running(
        self, worker: EnvironmentWorker, handle: EnvironmentExecutionHandle
    ) -> None:
        with self._lock:
            if (
                worker not in self._workers
                or len(self._detached) + self._creating_detached
                >= self._max_detached_workers
                or not worker._is_only_active(handle._state)
                or not worker.is_usable()
            ):
                return
            self._workers.remove(worker)
            if self._workers:
                self._next = self._next % len(self._workers)
            else:
                self._next = 0
            self._invalidate_affinities_locked(worker)
            self._detached.add(worker)
            self._cond.notify_all()
        self._retire_on_completion(worker, handle._future)

    def _retire_on_completion(self, worker: EnvironmentWorker, future: Future) -> None:
        def retire(_future: Future) -> None:
            def cleanup() -> None:
                with self._lock:
                    self._detached.discard(worker)
                    slot = self._slots.pop(worker, None)
                    self._cond.notify_all()
                if slot is None:
                    return
                try:
                    worker.close(wait=True)
                finally:
                    slot.release()

            threading.Thread(target=cleanup, daemon=True, name="tr-env-retire").start()

        future.add_done_callback(retire)

    def shutdown(self, wait: bool = True) -> None:
        with self._lock:
            self._epoch += 1
            self._sweeper_epoch += 1
            self._sweeper_thread = None
            self._cond.notify_all()
            workers = list(self._workers)
            self._workers = []
            self._detached.update(workers)
            disposed: list[tuple[EnvironmentWorker, _WorkerSlot | None]] = []
            for worker in list(self._detached):
                disposed.append((worker, self._slots.pop(worker, None)))
            for worker, slot in list(self._slots.items()):
                disposed.append((worker, slot))
            self._detached.clear()
            self._slots.clear()
            self._affinities.clear()
            self._lost_affinities.clear()
            self._next = 0
            self._budget.unregister_group(self)
            self._budget_registered = False
        for worker, slot in disposed:
            try:
                worker.close(wait)
            finally:
                if slot is not None:
                    slot.release()

"""Framed transport helpers for resident worker exchanges."""

from __future__ import annotations

import os
import pickle
import struct
from typing import Any

from multiprocessing.connection import Connection

from ._types import ProgressReport

# Four-byte length prefix matches multiprocessing.Connection's framing for
# messages below 2 GiB, so the raw-fd and fallback transports share a wire
# format.
_HEADER = struct.Struct("!I")
_RAW_FD_SUPPORTED = (
    os.name == "posix" and hasattr(os, "readv") and hasattr(os, "writev")
)
_SMALL_FRAME_LIMIT = 128 * 1024
_PICKLE_PROTOCOL = pickle.HIGHEST_PROTOCOL
_MAX_RETAINED_BUFFER = 8 * 1024 * 1024


def _small_value(value: Any) -> bool:
    """Return whether *value* is a small built-in scalar, string, or buffer."""
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is float:
        return True
    if kind is str:
        return len(value) <= _SMALL_FRAME_LIMIT
    if kind is bytes or kind is bytearray or kind is memoryview:
        return len(value) <= _SMALL_FRAME_LIMIT
    return False


def _small_dict(values: Any) -> bool:
    """Return whether every value in *values* is small and built-in."""
    for value in values:
        if not _small_value(value):
            return False
    return True


def _prefer_dump(obj: Any) -> bool:
    """Return whether *obj* matches a known small protocol message shape.

    Only exact built-in containers and known scalar/buffer values are
    inspected. Unknown or custom objects return ``False`` so they are pickled
    into the reusable streaming buffer without any pre-pickle traversal.
    """
    if type(obj) is not tuple or len(obj) != 2:
        return False
    payload = obj[1]
    kind = type(payload)
    if kind is dict:
        return _small_dict(payload.values())
    if kind is ProgressReport:
        detail = payload.detail
        if type(detail) is dict:
            return _small_dict(detail.values())
        return _small_value(detail)
    return _small_value(payload)


class _BufferWriter:
    """File-like adapter that serializes into a reusable bytearray."""

    __slots__ = ("_buffer", "_position")

    def __init__(self, buffer: bytearray) -> None:
        self._buffer = buffer
        self._position = 0

    def bind(self, buffer: bytearray, offset: int = 0) -> None:
        self._buffer = buffer
        self._position = offset

    @property
    def position(self) -> int:
        return self._position

    def write(self, data: Any) -> int:
        size = len(data)
        end = self._position + size
        buffer = self._buffer
        if end > len(buffer):
            new_size = max(end, len(buffer) * 2)
            buffer.extend(bytes(new_size - len(buffer)))
        buffer[self._position : end] = data
        self._position = end
        return size


class _IPCChannel:
    """Persistent framed channel for one resident worker pipe.

    Each frame carries a four-byte unsigned payload length followed by one
    pickle stream. Known small protocol messages are serialized with
    ``pickle.dumps`` and written with one vectored write, avoiding the
    per-message intermediate buffers of ``multiprocessing.Connection``. Other
    messages keep a reusable pickle buffer so large payloads and custom or
    cyclic objects stream without an extra allocation. Reads prefetch headers
    and small payloads into a reusable stream buffer; larger payloads are read
    directly into a retained receive buffer that stays bounded for oversized
    messages.
    """

    __slots__ = (
        "_connection",
        "_fd",
        "_send_buffer",
        "_writer",
        "_pickler",
        "_frame_size",
        "_send_header",
        "_pending_payload",
        "_recv_buffer",
        "_stream_buffer",
        "_stream_start",
        "_stream_end",
    )

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._fd = (
            connection.fileno()
            if _RAW_FD_SUPPORTED and callable(getattr(connection, "fileno", None))
            else None
        )
        self._send_buffer = bytearray(_HEADER.size)
        self._writer = _BufferWriter(self._send_buffer)
        self._pickler = self._new_pickler()
        self._frame_size = _HEADER.size
        self._send_header = bytearray(_HEADER.size)
        self._pending_payload: bytes | None = None
        self._recv_buffer = bytearray()
        self._stream_buffer: bytearray | None = None
        self._stream_start = 0
        self._stream_end = 0

    def _new_pickler(self) -> pickle.Pickler:
        return pickle.Pickler(self._writer, protocol=_PICKLE_PROTOCOL)

    def encode(self, obj: Any) -> None:
        """Serialize *obj* into a frame using the compact or streamed path."""
        if _prefer_dump(obj):
            self._pending_payload = pickle.dumps(obj, _PICKLE_PROTOCOL)
            self._frame_size = _HEADER.size
            return
        self._pending_payload = None
        writer = self._writer
        writer.bind(self._send_buffer, _HEADER.size)
        pickler = self._pickler
        try:
            pickler.dump(obj)
        except BaseException:
            self._pickler = self._new_pickler()
            raise
        pickler.clear_memo()
        payload_size = writer.position - _HEADER.size
        _HEADER.pack_into(self._send_buffer, 0, payload_size)
        self._frame_size = writer.position

    def _release_send_buffer(self) -> None:
        buffer = bytearray(_HEADER.size)
        self._send_buffer = buffer
        self._writer.bind(buffer, _HEADER.size)
        self._frame_size = _HEADER.size

    def write(self) -> None:
        """Write the encoded frame to the peer connection."""
        fd = self._fd
        payload = self._pending_payload
        if payload is not None:
            self._pending_payload = None
            if fd is None:
                self._connection.send_bytes(payload)
                return
            _HEADER.pack_into(self._send_header, 0, len(payload))
            total = _HEADER.size + len(payload)
            try:
                written = os.writev(fd, (self._send_header, payload))
            except InterruptedError:
                written = 0
            if written != total:
                self._write_remaining(fd, payload, written, total)
            return
        frame_size = self._frame_size
        try:
            if fd is None:
                with memoryview(self._send_buffer) as full:
                    payload_bytes = bytes(full[_HEADER.size : frame_size])
                self._connection.send_bytes(payload_bytes)
                return
            with memoryview(self._send_buffer) as full:
                view = full[:frame_size]
                offset = 0
                while offset < frame_size:
                    try:
                        written = os.write(fd, view[offset:])
                    except InterruptedError:
                        continue
                    if written == 0:
                        raise OSError("resident IPC write made no progress")
                    offset += written
        finally:
            if frame_size > _MAX_RETAINED_BUFFER:
                self._release_send_buffer()

    def _write_remaining(
        self, fd: int, payload: bytes, written: int, total: int
    ) -> None:
        while written < total:
            header = memoryview(self._send_header)
            data = memoryview(payload)
            if written < _HEADER.size:
                buffers: list[memoryview] = [header[written:], data]
            else:
                buffers = [data[written - _HEADER.size :]]
            try:
                count = os.writev(fd, buffers)
            except InterruptedError:
                continue
            if count == 0:
                raise OSError("resident IPC write made no progress")
            written += count

    def send_obj(self, obj: Any) -> None:
        """Encode and write one object frame."""
        self.encode(obj)
        self.write()

    def _fill(self, fd: int, buffer: bytearray) -> None:
        start = self._stream_start
        end = self._stream_end
        if start:
            remaining = end - start
            if remaining:
                buffer[:remaining] = memoryview(buffer)[start:end]
            start = 0
            end = remaining
        while True:
            try:
                if end:
                    count = os.readv(fd, (memoryview(buffer)[end:],))
                else:
                    count = os.readv(fd, (buffer,))
            except InterruptedError:
                continue
            if count == 0:
                if end == 0:
                    raise EOFError
                raise OSError("got end of file during message")
            self._stream_start = start
            self._stream_end = end + count
            return

    def _read_into(
        self, fd: int, buffer: bytearray, offset: int, payload_size: int
    ) -> None:
        with memoryview(buffer) as view:
            while offset < payload_size:
                try:
                    count = os.readv(fd, (view[offset:payload_size],))
                except InterruptedError:
                    continue
                if count == 0:
                    if offset == 0:
                        raise EOFError
                    raise OSError("got end of file during message")
                offset += count

    def _recv_large(self, fd: int, payload_size: int, prefix: memoryview) -> Any:
        if payload_size <= _MAX_RETAINED_BUFFER:
            target = self._recv_buffer
            if len(target) < payload_size:
                target.extend(bytes(payload_size - len(target)))
        else:
            target = bytearray(payload_size)
        offset = len(prefix)
        if offset:
            target[:offset] = prefix
        if offset < payload_size:
            self._read_into(fd, target, offset, payload_size)
        with memoryview(target) as view:
            return pickle.loads(view[:payload_size])

    def _recv_small(
        self, fd: int, buffer: bytearray, start: int, payload_size: int
    ) -> Any:
        total = _HEADER.size + payload_size
        while self._stream_end - self._stream_start < total:
            self._fill(fd, buffer)
            start = self._stream_start
        payload_start = start + _HEADER.size
        payload_end = payload_start + payload_size
        if payload_size <= 4096:
            obj = pickle.loads(buffer[payload_start:payload_end])
        else:
            with memoryview(buffer) as view:
                obj = pickle.loads(view[payload_start:payload_end])
        if payload_end == self._stream_end:
            self._stream_start = 0
            self._stream_end = 0
        else:
            self._stream_start = payload_end
        return obj

    def recv_obj(self) -> Any:
        """Read one object frame from the peer connection."""
        fd = self._fd
        if fd is None:
            return self._recv_fallback()
        buffer = self._stream_buffer
        if buffer is None:
            buffer = bytearray(_SMALL_FRAME_LIMIT + _HEADER.size)
            self._stream_buffer = buffer
        if self._stream_start == 0 and self._stream_end == 0:
            while True:
                try:
                    count = os.readv(fd, (buffer,))
                except InterruptedError:
                    continue
                break
            if count == 0:
                raise EOFError
            self._stream_end = count
        while self._stream_end - self._stream_start < _HEADER.size:
            self._fill(fd, buffer)
        start = self._stream_start
        (payload_size,) = _HEADER.unpack_from(buffer, start)
        total = _HEADER.size + payload_size
        if payload_size <= _SMALL_FRAME_LIMIT and total <= len(buffer):
            return self._recv_small(fd, buffer, start, payload_size)
        prefix_start = start + _HEADER.size
        prefix_end = min(self._stream_end, prefix_start + payload_size)
        with memoryview(buffer) as view:
            prefix = view[prefix_start:prefix_end]
            self._stream_start = 0
            self._stream_end = 0
            return self._recv_large(fd, payload_size, prefix)

    def _recv_fallback(self) -> Any:
        return pickle.loads(self._connection.recv_bytes())

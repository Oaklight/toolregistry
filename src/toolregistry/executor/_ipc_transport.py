"""Framed transport helpers for resident worker exchanges."""

from __future__ import annotations

import os
import pickle
import struct
from typing import Any

from multiprocessing.connection import Connection

_HEADER = struct.Struct("!Q")
_RAW_FD_SUPPORTED = os.name == "posix" and hasattr(os, "readv")
_MAX_RETAINED_BUFFER = 8 * 1024 * 1024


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

    Each frame carries an 8-byte unsigned payload length followed by one
    pickle stream. The channel keeps its send and receive buffers across
    messages, writes with a memoryview so partial writes do not copy the
    remaining payload, and reads payloads directly into the receive buffer.
    """

    __slots__ = (
        "_connection",
        "_use_raw_fd",
        "_send_buffer",
        "_writer",
        "_pickler",
        "_frame_size",
        "_recv_buffer",
        "_header_buffer",
    )

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._use_raw_fd = _RAW_FD_SUPPORTED and callable(
            getattr(connection, "fileno", None)
        )
        self._send_buffer = bytearray(_HEADER.size)
        self._writer = _BufferWriter(self._send_buffer)
        self._pickler = self._new_pickler()
        self._frame_size = _HEADER.size
        self._recv_buffer = bytearray()
        self._header_buffer = bytearray(_HEADER.size)

    def _new_pickler(self) -> pickle.Pickler:
        return pickle.Pickler(self._writer, protocol=pickle.HIGHEST_PROTOCOL)

    def _raw_fd(self) -> int | None:
        if not self._use_raw_fd:
            return None
        return self._connection.fileno()

    def encode(self, obj: Any) -> None:
        """Serialize *obj* into the reusable send buffer with a frame header."""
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
        fd = self._raw_fd()
        frame_size = self._frame_size
        try:
            if fd is None:
                self._connection.send_bytes(bytes(self._send_buffer[:frame_size]))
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

    def send_obj(self, obj: Any) -> None:
        """Encode and write one object frame."""
        self.encode(obj)
        self.write()

    def _read_exact(self, fd: int, buffer: bytearray, size: int) -> None:
        with memoryview(buffer) as view:
            offset = 0
            while offset < size:
                try:
                    count = os.readv(fd, [view[offset:size]])
                except InterruptedError:
                    continue
                if count == 0:
                    if offset == 0:
                        raise EOFError
                    raise OSError("got end of file during message")
                offset += count

    def recv_obj(self) -> Any:
        """Read one object frame from the peer connection."""
        fd = self._raw_fd()
        if fd is None:
            return self._recv_fallback()
        self._read_exact(fd, self._header_buffer, _HEADER.size)
        (payload_size,) = _HEADER.unpack_from(self._header_buffer)
        if payload_size <= _MAX_RETAINED_BUFFER:
            buffer = self._recv_buffer
            if len(buffer) < payload_size:
                new_size = min(
                    _MAX_RETAINED_BUFFER,
                    max(payload_size, len(buffer) * 2),
                )
                buffer.extend(bytes(new_size - len(buffer)))
            target = buffer
        else:
            target = bytearray(payload_size)
        if payload_size:
            self._read_exact(fd, target, payload_size)
        with memoryview(target) as view:
            return pickle.loads(view[:payload_size])

    def _recv_fallback(self) -> Any:
        frame = self._connection.recv_bytes()
        if len(frame) < _HEADER.size:
            raise OSError("truncated resident IPC frame")
        (payload_size,) = _HEADER.unpack_from(frame)
        if len(frame) != _HEADER.size + payload_size:
            raise OSError("resident IPC frame length mismatch")
        with memoryview(frame) as view:
            return pickle.loads(view[_HEADER.size :])

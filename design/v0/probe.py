"""Run with host Python and pass the target Python executable as argv[1]."""

import json
import struct
import subprocess
import sys
from pathlib import Path


def send(stream, data):
    payload = json.dumps(data, allow_nan=False).encode()
    stream.write(struct.pack(">I", len(payload)) + payload)
    stream.flush()


def receive(stream):
    size = struct.unpack(">I", stream.read(4))[0]
    if size > 65536:
        raise ValueError("oversized probe frame")
    return json.loads(stream.read(size))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        import math

        send(sys.stdout.buffer, [1, sys.version.split()[0], sys.prefix])
        send(sys.stdout.buffer, math.prod(receive(sys.stdin.buffer)))
    else:
        result = subprocess.run(
            [sys.argv[1], "-I", str(Path(__file__).resolve())],
            input=struct.pack(">I", 6) + b"[6, 7]",
            capture_output=True,
            check=True,
            timeout=10,
        )
        import io

        frames = io.BytesIO(result.stdout)
        version, target, prefix = receive(frames)
        value = receive(frames)
        if version != 1 or value != 42 or frames.read():
            raise ValueError("invalid reply")
        print(sys.version.split()[0], target, prefix, value)

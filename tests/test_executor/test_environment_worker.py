import asyncio
import importlib.util
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import time
import venv

import pytest

from toolregistry.api import ExecutionEngine
from toolregistry.executor._environment_worker import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    EnvironmentAffinityLost,
    EnvironmentCallError,
    EnvironmentExecutionHandle,
    EnvironmentHandshakeError,
    EnvironmentProtocolError,
    EnvironmentQueueFull,
    EnvironmentTarget,
    EnvironmentUnknownOutcome,
    EnvironmentValueError,
    EnvironmentWorker,
    EnvironmentWorkerBudget,
    EnvironmentWorkerLost,
    FrameChannel,
    decode_frame_body,
    encode_frame,
    normalize_json_value,
)
from toolregistry.executor._types import CancelledError, ExecutionContext

FIXTURE_SOURCE = """
import asyncio
import os
import sys
import time

_state = 0


def add(a, b):
    return a + b


def echo(value):
    return value


def emit(_ctx, value):
    _ctx.report_progress(0.5, "working", {"phase": "first", "value": value})
    _ctx.report_result({"partial": value})
    return {"final": value}


def emit_many(_ctx):
    for index in range(5):
        _ctx.report_progress(index / 5.0, f"step-{index}", index)
    return "many"


async def async_add(a, b):
    await asyncio.sleep(0.01)
    return a + b


def slow_coop(_ctx):
    for _ in range(1000):
        _ctx.check_cancelled()
        time.sleep(0.01)
    return "done"


def slow_block(seconds=10):
    time.sleep(seconds)
    return "slept"


def slow(seconds):
    time.sleep(seconds)
    return "slept"


def slow_pid(seconds):
    time.sleep(seconds)
    return os.getpid()


def crash(marker):
    with open(marker, "a") as handle:
        handle.write("once\\n")
    os._exit(7)


def mark(marker, value):
    with open(marker, "a") as handle:
        handle.write(f"{value}\\n")
    return value


def bump(value):
    global _state
    _state += value
    return _state


def pid():
    return os.getpid()


def boom():
    raise ValueError("bad thing")


def bad_result():
    return object()


def bad_nested():
    return {"ok": 1, "bad": object()}


def noise():
    sys.stdout.write("o" * 200000)
    sys.stdout.flush()
    sys.stderr.write("e" * 200000)
    sys.stderr.flush()
    return 42


def runtime_info():
    return {
        "prefix": sys.prefix,
        "executable": sys.executable,
        "sys_path": list(sys.path),
        "cwd": os.getcwd(),
    }


class Box:
    def __init__(self):
        self.value = 0

    def add(self, amount):
        self.value += amount
        return self.value

    def pid(self):
        return os.getpid()

    def emit(self, _ctx, value):
        _ctx.report_progress(0.25, "box", {"before": self.value})
        return self.value + value

    @staticmethod
    def static_add(a, b):
        return a + b

    @classmethod
    def cls_name(cls):
        return cls.__name__


class CannotInstantiate:
    def __init__(self):
        raise RuntimeError("no instance")

    def method(self):
        return 1

    @staticmethod
    def static_value():
        return 99

    @classmethod
    def cls_value(cls):
        return cls.__name__
"""


class _TargetVenv:
    def __init__(self, python: str, prefix: str, purelib: str) -> None:
        self.python = python
        self.prefix = prefix
        self.purelib = purelib


@pytest.fixture(scope="module")
def target_venv(tmp_path_factory):
    root = tmp_path_factory.mktemp("env-venv")
    venv_dir = root / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
    python = str(venv_dir / "bin" / "python")
    purelib = subprocess.check_output(
        [
            python,
            "-I",
            "-c",
            "import sysconfig; print(sysconfig.get_paths()['purelib'])",
        ],
        text=True,
    ).strip()
    package = pathlib.Path(purelib) / "env_fixture_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "tools.py").write_text(FIXTURE_SOURCE)
    return _TargetVenv(python, str(venv_dir), purelib)


@pytest.fixture
def target(target_venv):
    return target_venv


@pytest.fixture
def worker_factory(target):
    workers = []

    def make(**kwargs):
        kwargs.setdefault("generation_id", "gen-1")
        worker = EnvironmentWorker(target.python, **kwargs)
        workers.append(worker)
        return worker

    yield make
    for worker in workers:
        try:
            worker.close(wait=False)
        except BaseException:
            pass


@pytest.fixture
def engine_factory():
    engines = []

    def make(**kwargs):
        engine = ExecutionEngine(**kwargs)
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        try:
            engine.shutdown(wait=False)
        except BaseException:
            pass


def _target(env_id="env-1", gen_id="gen-1", **overrides):
    values = {
        "environment_id": env_id,
        "generation_id": gen_id,
        "interpreter": overrides.pop("interpreter", None),
        "source_id": "source-1",
        "module": "env_fixture_pkg.tools",
        "qualname": "add",
        "schema": {"type": "object"},
        "tool_id": "tool-1",
    }
    values.update(overrides)
    return EnvironmentTarget(**values)


def _call(
    worker,
    qualname,
    arguments=None,
    *,
    module="env_fixture_pkg.tools",
    **options,
):
    return worker.call(module, qualname, arguments or {}, **options)


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _wait_dispatched(handle, timeout=5.0):
    assert _wait_until(
        lambda: handle._state.dispatched and handle._future.running(), timeout
    )


def _write_fake_bootstrap(tmp_path, body, name="fake_worker.py"):
    script = pathlib.Path(tmp_path) / name
    template = """
import argparse
import json
import os
import socket
import struct
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument("--fd", type=int, required=True)
parser.add_argument("--generation", required=True)
args = parser.parse_args()
sock = socket.socket(fileno=args.fd)


def send_obj(obj):
    body = json.dumps(obj, separators=(",", ":")).encode()
    sock.sendall(struct.pack("!I", len(body)) + body)


def send_raw(body):
    sock.sendall(struct.pack("!I", len(body)) + body)


def recv_obj():
    header = b""
    while len(header) < 4:
        chunk = sock.recv(4 - len(header))
        if not chunk:
            raise EOFError
        header += chunk
    (size,) = struct.unpack("!I", header)
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return json.loads(data)


def hello(**overrides):
    payload = {
        "protocol": 1,
        "python_version": "%d.%d.%d" % sys.version_info[:3],
        "prefix": sys.prefix,
        "generation": args.generation,
        "capabilities": ["call", "cancel", "discover"],
    }
    payload.update(overrides)
    send_obj({"type": "hello", "request_id": None, "payload": payload})


__BODY__
"""
    script.write_text(template.replace("__BODY__", body))
    return script


def _hello_message(**overrides):
    payload = {
        "protocol": PROTOCOL_VERSION,
        "python_version": "3.10.12",
        "prefix": "/tmp/venv",
        "generation": "gen-1",
        "capabilities": ["call", "cancel", "discover"],
    }
    payload.update(overrides)
    return {"type": "hello", "request_id": None, "payload": payload}


# ---------------------------------------------------------------------------
# Framing and value contract
# ---------------------------------------------------------------------------


def test_value_contract_accepts_and_copies():
    shared = [1, 2]
    value = {
        "none": None,
        "bool": True,
        "int": 7,
        "float": 1.5,
        "str": "text",
        "array": [shared, shared, (3, 4)],
    }
    normalized = normalize_json_value(value)
    assert normalized == {
        "none": None,
        "bool": True,
        "int": 7,
        "float": 1.5,
        "str": "text",
        "array": [[1, 2], [1, 2], [3, 4]],
    }
    assert normalized["array"][0] is not normalized["array"][1]
    assert normalized["array"][2] == [3, 4]


def test_value_contract_rejects_with_paths():
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(EnvironmentValueError) as exc_info:
        normalize_json_value({"a": [cyclic]})
    assert exc_info.value.path == "$.a[0][0]"
    assert "cycle" in str(exc_info.value)

    with pytest.raises(EnvironmentValueError) as exc_info:
        normalize_json_value({"a": float("nan")})
    assert exc_info.value.path == "$.a"
    assert "non-finite" in str(exc_info.value)

    with pytest.raises(EnvironmentValueError) as exc_info:
        normalize_json_value({"a": [1, {"b": object()}]})
    assert exc_info.value.path == "$.a[1].b"
    assert "unsupported" in str(exc_info.value)

    with pytest.raises(EnvironmentValueError) as exc_info:
        normalize_json_value({1: "coerced"})
    assert exc_info.value.path == "$"
    assert "keys must be strings" in str(exc_info.value)

    for unsupported in (b"bytes", {1, 2}, pathlib.Path("."), object()):
        with pytest.raises(EnvironmentValueError):
            normalize_json_value({"value": unsupported})


def test_frame_roundtrip_exact_and_pipelined_reads():
    message = {
        "type": "call",
        "request_id": "r1",
        "payload": {"value": {"nested": [1, 2, 3]}},
    }
    encoded = encode_frame(message)
    assert struct.unpack("!I", encoded[:4])[0] == len(encoded) - 4
    assert decode_frame_body(encoded[4:]) == message

    left, right = socket.socketpair()
    try:
        left.sendall(encoded[:2])
        left.sendall(encoded[2:9])
        left.sendall(encoded[9:])
        channel = FrameChannel(right)
        assert channel.recv_message() == message
        first = {"type": "discover", "request_id": "d1", "payload": {}}
        second = {"type": "shutdown", "request_id": "s1", "payload": {}}
        left.sendall(encode_frame(first) + encode_frame(second))
        assert channel.recv_message() == first
        assert channel.recv_message() == second
    finally:
        left.close()
        right.close()


def test_frame_rejects_zero_and_oversized_before_allocation():
    leave = {"type": "result", "request_id": "r", "payload": {"value": 1}}
    with pytest.raises(EnvironmentProtocolError, match="zero-length"):
        decode_frame_body(b"")
    oversized = encode_frame(leave)
    with pytest.raises(EnvironmentProtocolError, match="exceeds maximum"):
        decode_frame_body(oversized[4:], max_frame_bytes=16)
    with pytest.raises(EnvironmentProtocolError, match="exceeds maximum"):
        encode_frame(leave, max_frame_bytes=16)

    left, right = socket.socketpair()
    try:
        channel = FrameChannel(right)
        left.sendall(struct.pack("!I", 0))
        with pytest.raises(EnvironmentProtocolError, match="zero-length"):
            channel.recv_message()
        left.sendall(struct.pack("!I", MAX_FRAME_BYTES + 1))
        right.settimeout(0.5)
        start = time.monotonic()
        with pytest.raises(EnvironmentProtocolError, match="exceeds maximum"):
            channel.recv_message()
        assert time.monotonic() - start < 0.4
        right.settimeout(None)
        left.sendall(struct.pack("!I", 10) + b"short")
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(EnvironmentProtocolError, match="truncated"):
            channel.recv_message()
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'"text"',
        b"\xff\xfe",
        b'{"type":"hello","type":"hello","request_id":null,"payload":{}}',
        b'{"type":"result","request_id":"r","payload":{"value":1e400}}',
        b'{"type":"result","request_id":"r","payload":{"value":NaN}}',
        b'{"type":"call","request_id":"r"}',
        b'{"type":"call","request_id":"","payload":{}}',
        b'{"type":"hello","request_id":"x","payload":{}}',
        b'{"type":"result","request_id":"r","payload":[]}',
    ],
)
def test_frame_rejects_malformed_duplicates_and_nonfinite(body):
    with pytest.raises(EnvironmentProtocolError):
        decode_frame_body(body)


def test_envelope_requires_exact_keys():
    with pytest.raises(EnvironmentProtocolError):
        encode_frame({"type": "call", "request_id": "r"})
    with pytest.raises(EnvironmentProtocolError):
        encode_frame({"type": "call", "request_id": "r", "payload": {}, "extra": 1})
    with pytest.raises(EnvironmentProtocolError):
        encode_frame({"type": "", "request_id": "r", "payload": {}})


# ---------------------------------------------------------------------------
# Handshake and launch
# ---------------------------------------------------------------------------


def test_handshake_launch_and_verify(worker_factory, target):
    worker = worker_factory(expected_prefix=target.prefix)
    hello = worker.start()
    assert hello["protocol"] == PROTOCOL_VERSION
    assert hello["prefix"] == target.prefix
    assert hello["generation"] == "gen-1"
    assert set(hello["capabilities"]) == {"call", "cancel", "discover"}
    assert hello["python_version"].startswith(
        f"{sys.version_info.major}.{sys.version_info.minor}."
    )
    assert worker.alive
    assert worker.started
    assert worker.start() == hello
    assert worker.hello == hello


def test_handshake_verify_rejections(worker_factory, target):
    worker = worker_factory(
        generation_id="gen-1",
        required_capabilities=("call", "hidden"),
    )
    with pytest.raises(EnvironmentHandshakeError, match="missing required"):
        worker._verify_hello(_hello_message(capabilities=["call"]))
    with pytest.raises(EnvironmentHandshakeError, match="protocol mismatch"):
        worker._verify_hello(_hello_message(protocol=2))
    with pytest.raises(EnvironmentHandshakeError, match="generation mismatch"):
        worker._verify_hello(_hello_message(generation="other"))
    with pytest.raises(EnvironmentHandshakeError, match="python version mismatch"):
        worker.expected_python_version = "9.9"
        worker._verify_hello(_hello_message())
    worker.expected_python_version = None
    with pytest.raises(EnvironmentHandshakeError, match="prefix mismatch"):
        worker.expected_prefix = "/tmp/other-venv"
        worker._verify_hello(_hello_message())
    worker.expected_prefix = None
    with pytest.raises(EnvironmentHandshakeError, match="absolute path"):
        worker._verify_hello(_hello_message(prefix="relative"))
    with pytest.raises(EnvironmentHandshakeError, match="duplicates"):
        worker._verify_hello(_hello_message(capabilities=["call", "call"]))
    with pytest.raises(EnvironmentHandshakeError, match="keys mismatch"):
        worker._verify_hello(_hello_message(extra=1))

    with pytest.raises(EnvironmentHandshakeError, match="prefix mismatch"):
        worker_factory(expected_prefix="/definitely/not/the/venv").start()
    with pytest.raises(EnvironmentHandshakeError, match="python version mismatch"):
        worker_factory(expected_python_version="1.2.3").start()
    with pytest.raises(EnvironmentHandshakeError, match="missing required"):
        worker_factory(required_capabilities=("teleport",)).start()


def test_handshake_timeout_and_exit_diagnostics(tmp_path, target):
    timeout_script = tmp_path / "sleep_forever.py"
    timeout_script.write_text("import time\ntime.sleep(30)\n")
    worker = EnvironmentWorker(
        target.python,
        generation_id="gen-timeout",
        bootstrap_path=str(timeout_script),
        handshake_timeout=0.2,
    )
    try:
        start = time.monotonic()
        with pytest.raises(EnvironmentHandshakeError, match="timed out"):
            worker.start()
        assert time.monotonic() - start < 3
    finally:
        worker.close(wait=False)

    exit_script = tmp_path / "exit_worker.py"
    exit_script.write_text(
        "import sys\nsys.stderr.write('worker-diag\\n')\n"
        "sys.stderr.flush()\nsys.exit(3)\n"
    )
    worker = EnvironmentWorker(
        target.python,
        generation_id="gen-exit",
        bootstrap_path=str(exit_script),
        handshake_timeout=5,
    )
    try:
        with pytest.raises(EnvironmentHandshakeError, match="exited before handshake"):
            worker.start()
    finally:
        worker.close(wait=False)


def test_worker_launches_isolated_and_host_does_not_import_target(
    worker_factory, target
):
    assert importlib.util.find_spec("env_fixture_pkg") is None
    worker = worker_factory()
    info = _call(worker, "runtime_info").result(10)
    assert info["prefix"] == target.prefix
    assert os.path.realpath(info["executable"]) == os.path.realpath(target.python)
    assert info["cwd"] not in info["sys_path"]
    assert not any(
        entry and os.path.abspath(entry) == str(pathlib.Path(__file__).parent)
        for entry in info["sys_path"]
    )
    assert "env_fixture_pkg" not in sys.modules


def test_instance_method_resolution_cache_and_ctx_injection(worker_factory):
    worker = worker_factory()
    assert _call(worker, "Box.add", {"amount": 2}).result(10) == 2
    assert _call(worker, "Box.add", {"amount": 3}).result(10) == 5
    events = []
    handle = _call(worker, "Box.emit", {"value": 10})
    handle.on_progress(events.append)
    assert handle.result(10) == 15
    assert [
        (event.kind, event.fraction, event.message, event.detail) for event in events
    ] == [("progress", 0.25, "box", {"before": 5})]
    assert _call(worker, "Box.static_add", {"a": 2, "b": 3}).result(10) == 5
    assert _call(worker, "Box.cls_name").result(10) == "Box"
    assert _call(worker, "CannotInstantiate.static_value").result(10) == 99
    assert (
        _call(worker, "CannotInstantiate.cls_value").result(10) == "CannotInstantiate"
    )
    with pytest.raises(EnvironmentCallError) as exc_info:
        _call(worker, "CannotInstantiate.method").result(10)
    assert exc_info.value.code == "instance_error"
    assert exc_info.value.exception_type == "RuntimeError"
    assert _call(worker, "Box.add", {"amount": 1}).result(10) == 6


def test_instance_cache_is_per_worker_and_cleared_on_loss(
    engine_factory, target, tmp_path
):
    engine = engine_factory()
    base = _target(interpreter=target.python)
    engine._register_environment_group(base, max_workers=1, cancel_grace=0.2)
    box_add = _target(interpreter=target.python, qualname="Box.add")
    box_pid = _target(interpreter=target.python, qualname="Box.pid")
    pid1 = engine._submit_environment(box_pid, {}).result(10)
    assert engine._submit_environment(box_add, {"amount": 2}).result(10) == 2
    assert engine._submit_environment(box_add, {"amount": 3}).result(10) == 5
    marker = str(tmp_path / "instance-crash.txt")
    crash = _target(interpreter=target.python, qualname="crash")
    with pytest.raises(EnvironmentUnknownOutcome):
        engine._submit_environment(crash, {"marker": marker}).result(10)
    assert engine._submit_environment(box_pid, {}).result(10) != pid1
    assert engine._submit_environment(box_add, {"amount": 2}).result(10) == 2


def test_instance_method_affinity_pins_worker_state(engine_factory, target):
    engine = engine_factory()
    base = _target(interpreter=target.python)
    engine._register_environment_group(base, max_workers=2)
    box_add = _target(interpreter=target.python, qualname="Box.add")
    box_pid = _target(interpreter=target.python, qualname="Box.pid")
    pid1 = engine._submit_environment(box_pid, {}, affinity="box").result(10)
    pid2 = engine._submit_environment(box_pid, {}, affinity="box").result(10)
    assert pid1 == pid2
    assert (
        engine._submit_environment(box_add, {"amount": 1}, affinity="box").result(10)
        == 1
    )
    assert (
        engine._submit_environment(box_add, {"amount": 2}, affinity="box").result(10)
        == 3
    )


def test_execution_mixin_binds_environment_submission(engine_factory, target):
    from toolregistry._mixins.execution import ExecutionMixin

    engine = engine_factory()
    base = _target(interpreter=target.python)
    engine._register_environment_group(base)

    class CallableWithTarget:
        environment_target = base

    class DummyTool:
        name = "dummy"
        callable = CallableWithTarget()

        def run(self, parameters, *, ctx=None):
            raise AssertionError("host callable must not run")

        async def arun(self, parameters, *, ctx=None):
            raise AssertionError("host callable must not run")

    class Harness:
        _engine = engine
        _resident_bindings: dict = {}

    submit_fn = ExecutionMixin._submission_for(Harness(), DummyTool())
    assert callable(getattr(submit_fn, "_environment_submission", None))
    assert engine.inline_backend.submit(submit_fn, {"a": 2, "b": 3}).result(10) == 5

    class ToolWithAttribute(DummyTool):
        _environment_target = base

    class EmptyCallable:
        pass

    ToolWithAttribute.callable = EmptyCallable()
    submit_fn = ExecutionMixin._submission_for(Harness(), ToolWithAttribute())
    assert engine.thread_backend.submit(submit_fn, {"a": 4, "b": 5}).result(10) == 9

    class CallableWithSubmission:
        @staticmethod
        def environment_submission(kwargs, **options):
            return engine._submit_environment(base, kwargs, **options)

    class ToolWithSubmission(DummyTool):
        callable = CallableWithSubmission()

    submit_fn = ExecutionMixin._submission_for(Harness(), ToolWithSubmission())
    assert engine.process_backend.submit(submit_fn, {"a": 6, "b": 7}).result(10) == 13


# ---------------------------------------------------------------------------
# Discovery forwarding seam
# ---------------------------------------------------------------------------


def _copy_bootstrap(tmp_path):
    spec = importlib.util.find_spec("toolregistry.executor._environment_worker")
    source = pathlib.Path(spec.origin)
    destination = pathlib.Path(tmp_path) / "_environment_worker.py"
    shutil.copy(source, destination)
    return destination


def test_discover_forwards_payload_unchanged(worker_factory, target, tmp_path):
    _copy_bootstrap(tmp_path)
    (tmp_path / "_environment_discovery.py").write_text(
        "def discover(payload):\n"
        "    module = payload.get('module')\n"
        "    if module == 'boom':\n"
        "        raise RuntimeError('discover exploded')\n"
        "    if module == 'non_dict':\n"
        "        return ['not', 'a', 'dict']\n"
        "    if module == 'slow':\n"
        "        import time\n"
        "        time.sleep(2)\n"
        "    return {'received': payload, 'ok': True}\n"
    )
    worker = worker_factory(
        bootstrap_path=str(tmp_path / "_environment_worker.py"),
        required_capabilities=("call", "discover"),
    )
    payload = {
        "module": "some.package",
        "qualname": "Thing.run",
        "selection": ["a", "b"],
        "nested": {"items": [1, 2]},
    }
    result = worker.discover(payload)
    assert result == {"received": payload, "ok": True}
    assert result["received"] is not payload

    with pytest.raises(EnvironmentCallError) as exc_info:
        worker.discover({"module": "boom"})
    assert exc_info.value.code == "discovery_error"
    assert "discover exploded" in exc_info.value.message

    with pytest.raises(EnvironmentCallError) as exc_info:
        worker.discover({"module": "non_dict"})
    assert exc_info.value.code == "discovery_error"

    with pytest.raises(TimeoutError, match="discover timed out"):
        worker.discover({"module": "slow"}, timeout=0.1)
    assert not worker.alive
    with pytest.raises(EnvironmentWorkerLost):
        _call(worker, "add", {"a": 1, "b": 2})


def test_discover_unavailable_without_module(worker_factory, tmp_path):
    _copy_bootstrap(tmp_path)
    worker = worker_factory(
        bootstrap_path=str(tmp_path / "_environment_worker.py"),
        required_capabilities=("call", "discover"),
    )
    with pytest.raises(EnvironmentCallError) as exc_info:
        worker.discover({"module": "some.package"})
    assert exc_info.value.code == "discovery_unavailable"
    assert worker.alive


def test_discover_requires_advertised_capability(worker_factory):
    worker = worker_factory(required_capabilities=("call",))
    worker._verify_hello(_hello_message(capabilities=["call"]))
    worker.start()
    worker._capabilities = frozenset({"call"})
    with pytest.raises(EnvironmentHandshakeError, match="discover"):
        worker.discover({"module": "x"})


# ---------------------------------------------------------------------------
# Calls, progress/chunks, values, errors
# ---------------------------------------------------------------------------


def test_call_success_values_progress_chunks_and_async(worker_factory):
    worker = worker_factory()
    assert _call(worker, "add", {"a": 2, "b": 3}).result(10) == 5
    nested = {
        "null": None,
        "bool": False,
        "int": 9,
        "float": 2.5,
        "str": "value",
        "list": [1, {"inner": [True, None]}],
    }
    assert _call(worker, "echo", {"value": nested}).result(10) == nested
    assert _call(worker, "echo", {"value": (1, 2)}).result(10) == [1, 2]

    events = []
    handle = _call(worker, "emit", {"value": 7})
    handle.on_progress(events.append)
    assert handle.result(10) == {"final": 7}
    assert [
        (event.kind, event.fraction, event.message, event.detail) for event in events
    ] == [
        ("progress", 0.5, "working", {"phase": "first", "value": 7}),
        ("result", None, "", {"partial": 7}),
    ]

    many = []
    handle = _call(worker, "emit_many")
    handle.on_progress(lambda event: many.append(event.detail))
    assert handle.result(10) == "many"
    assert many == [0, 1, 2, 3, 4]

    async_handle = _call(worker, "async_add", {"a": 4, "b": 5})
    assert asyncio.run(async_handle.result_async(timeout=10)) == 9

    handle = _call(worker, "slow", {"seconds": 0.1})
    with pytest.raises(TimeoutError):
        handle.result(0.01)
    assert handle.result(5) == "slept"


def test_call_errors_and_boundary_result_paths(worker_factory):
    worker = worker_factory()
    with pytest.raises(EnvironmentCallError) as exc_info:
        _call(worker, "missing_function").result(10)
    assert exc_info.value.code == "callable_not_found"

    with pytest.raises(EnvironmentCallError) as exc_info:
        worker.call("no_such_module_xyz", "fn", {}).result(10)
    assert exc_info.value.code == "import_error"

    with pytest.raises(EnvironmentCallError) as exc_info:
        _call(worker, "boom").result(10)
    assert exc_info.value.code == "exception"
    assert exc_info.value.exception_type == "ValueError"
    assert "bad thing" in exc_info.value.message

    with pytest.raises(EnvironmentCallError) as exc_info:
        _call(worker, "bad_result").result(10)
    assert exc_info.value.code == "invalid_value"
    assert exc_info.value.path == "$"

    with pytest.raises(EnvironmentCallError) as exc_info:
        _call(worker, "bad_nested").result(10)
    assert exc_info.value.code == "invalid_value"
    assert exc_info.value.path == "$.bad"
    assert _call(worker, "add", {"a": 1, "b": 1}).result(10) == 2


def test_call_argument_value_rejection_and_worker_reuse(worker_factory):
    worker = worker_factory()
    cyclic = []
    cyclic.append(cyclic)
    cases = [
        ({"a": object(), "b": 1}, "$.a"),
        ({"a": {"b": [1, float("inf")]}, "b": 1}, "$.a.b[1]"),
        ({"a": cyclic, "b": 1}, "$.a[0]"),
        ({1: 2}, "$"),
    ]
    for arguments, path in cases:
        with pytest.raises(EnvironmentValueError) as exc_info:
            _call(worker, "add", arguments)
        assert exc_info.value.path == path
    with pytest.raises(EnvironmentValueError):
        worker.call("env_fixture_pkg.tools", "add", ["not", "object"])
    assert _call(worker, "add", {"a": 5, "b": 6}).result(10) == 11


def test_worker_stdout_and_stderr_drained_separately(worker_factory):
    worker = worker_factory()
    assert _call(worker, "noise").result(10) == 42
    assert worker.alive
    assert len(worker.stdout_tail) <= 65536
    assert len(worker.stderr_tail) <= 65536
    assert "o" in worker.stdout_tail and "e" in worker.stderr_tail
    assert _call(worker, "add", {"a": 1, "b": 2}).result(10) == 3


# ---------------------------------------------------------------------------
# Cancellation, deadlines, queue and worker loss
# ---------------------------------------------------------------------------


def test_cooperative_cancel_keeps_worker_usable(worker_factory):
    worker = worker_factory()
    handle = _call(worker, "slow_coop")
    _wait_dispatched(handle)
    assert handle.cancel()
    assert not handle.cancel()
    with pytest.raises(CancelledError):
        handle.result(5)
    assert worker.alive
    assert _call(worker, "add", {"a": 3, "b": 4}).result(10) == 7


def test_cancel_unresponsive_retires_after_grace(worker_factory, tmp_path):
    worker = worker_factory(cancel_grace=0.2)
    marker = str(tmp_path / "marker.txt")
    handle = _call(worker, "slow_block", {"seconds": 10})
    _wait_dispatched(handle)
    assert handle.cancel()
    start = time.monotonic()
    with pytest.raises(EnvironmentUnknownOutcome, match="outcome unknown"):
        handle.result(5)
    assert time.monotonic() - start < 3
    assert not worker.alive
    with pytest.raises(EnvironmentWorkerLost):
        _call(worker, "mark", {"marker": marker, "value": "x"})
    assert not os.path.exists(marker)


def test_queued_cancel_never_dispatches(worker_factory, tmp_path):
    worker = worker_factory(cancel_grace=0.2)
    marker = str(tmp_path / "queued.txt")
    blocker = _call(worker, "slow_block", {"seconds": 10})
    _wait_dispatched(blocker)
    queued = _call(worker, "mark", {"marker": marker, "value": "queued"})
    assert queued.cancel()
    with pytest.raises(CancelledError):
        queued.result(5)
    assert blocker.cancel()
    with pytest.raises(EnvironmentUnknownOutcome):
        blocker.result(5)
    assert not os.path.exists(marker)


def test_deadlines_and_queue_timeout(engine_factory, target):
    engine = engine_factory()
    target_call = _target(interpreter=target.python)
    engine._register_environment_group(target_call, cancel_grace=0.2)
    slow_target = _target(interpreter=target.python, qualname="slow_block")
    with pytest.raises(TimeoutError, match="execution deadline"):
        engine._submit_environment(
            slow_target, {"seconds": 10}, execution_timeout=0.1
        ).result(5)
    assert engine._submit_environment(target_call, {"a": 2, "b": 3}).result(10) == 5

    slow = _target(interpreter=target.python, qualname="slow")
    handle = engine._submit_environment(slow, {"seconds": 0.3})
    _wait_dispatched(handle)
    queued = engine._submit_environment(
        target_call, {"a": 1, "b": 1}, queue_timeout=0.01
    )
    with pytest.raises(TimeoutError, match="queue deadline"):
        queued.result(5)
    assert handle.result(5) == "slept"

    coop = _target(interpreter=target.python, qualname="slow_coop")
    with pytest.raises(TimeoutError, match="execution deadline"):
        engine._submit_environment(coop, {}, execution_timeout=0.1).result(5)
    assert engine._submit_environment(target_call, {"a": 4, "b": 4}).result(10) == 8


def test_worker_crash_unknown_outcome_no_replay_and_replacement(
    engine_factory, target, tmp_path
):
    engine = engine_factory()
    base = _target(interpreter=target.python)
    engine._register_environment_group(base, cancel_grace=0.2)
    pid1 = engine._submit_environment(
        _target(interpreter=target.python, qualname="pid"), {}
    ).result(10)
    marker = str(tmp_path / "crash.txt")
    crash = _target(interpreter=target.python, qualname="crash")
    with pytest.raises(EnvironmentUnknownOutcome, match="outcome unknown"):
        engine._submit_environment(crash, {"marker": marker}).result(10)
    assert pathlib.Path(marker).read_text() == "once\n"
    pid2 = engine._submit_environment(
        _target(interpreter=target.python, qualname="pid"), {}
    ).result(10)
    assert pid2 != pid1
    assert pathlib.Path(marker).read_text() == "once\n"


def test_fake_worker_protocol_failures(worker_factory, tmp_path):
    script = _write_fake_bootstrap(
        tmp_path,
        """
hello()
message = recv_obj()
send_obj({
    "type": "result",
    "request_id": "unknown-request",
    "payload": {"value": 1},
})
time.sleep(1)
""",
    )
    worker = worker_factory(bootstrap_path=str(script))
    handle = _call(worker, "add", {"a": 1, "b": 2})
    with pytest.raises(EnvironmentProtocolError) as exc_info:
        handle.result(5)
    assert exc_info.value.outcome_unknown is True
    assert not worker.alive


def test_fake_worker_nonmonotonic_sequence_and_malformed_frame(
    worker_factory, tmp_path
):
    script = _write_fake_bootstrap(
        tmp_path,
        """
hello()
message = recv_obj()
rid = message["request_id"]
send_obj({
    "type": "progress",
    "request_id": rid,
    "payload": {"sequence": 1, "fraction": 0.5, "message": "ok", "detail": None},
})
send_obj({
    "type": "progress",
    "request_id": rid,
    "payload": {"sequence": 1, "fraction": 0.6, "message": "dup", "detail": None},
})
time.sleep(1)
""",
        name="fake_seq.py",
    )
    worker = worker_factory(bootstrap_path=str(script))
    events = []
    handle = _call(worker, "add", {"a": 1, "b": 2})
    handle.on_progress(events.append)
    with pytest.raises(EnvironmentProtocolError, match="sequence"):
        handle.result(5)
    assert [event.message for event in events] == ["ok"]
    assert not worker.alive

    malformed = _write_fake_bootstrap(
        tmp_path,
        """
hello()
recv_obj()
send_raw(b"not json")
time.sleep(1)
""",
        name="fake_malformed.py",
    )
    worker = worker_factory(bootstrap_path=str(malformed))
    handle = _call(worker, "add", {"a": 1, "b": 2})
    with pytest.raises(EnvironmentProtocolError) as exc_info:
        handle.result(5)
    assert exc_info.value.outcome_unknown is True
    assert not worker.alive


def test_fake_worker_eof_mid_call_is_unknown_outcome(worker_factory, tmp_path):
    script = _write_fake_bootstrap(
        tmp_path,
        """
hello()
recv_obj()
sys.exit(0)
""",
    )
    worker = worker_factory(bootstrap_path=str(script))
    handle = _call(worker, "add", {"a": 1, "b": 2})
    with pytest.raises(EnvironmentUnknownOutcome, match="outcome unknown"):
        handle.result(5)
    assert not worker.alive


def test_fake_worker_late_progress_ignored_and_duplicate_terminal_rejected(
    worker_factory, tmp_path
):
    late = _write_fake_bootstrap(
        tmp_path,
        """
hello()
first = recv_obj()
rid = first["request_id"]
send_obj({"type": "result", "request_id": rid, "payload": {"value": "first"}})
send_obj({
    "type": "progress",
    "request_id": rid,
    "payload": {"sequence": 1, "fraction": 0.2, "message": "late", "detail": None},
})
second = recv_obj()
rid2 = second["request_id"]
send_obj({"type": "result", "request_id": rid2, "payload": {"value": "second"}})
time.sleep(1)
""",
        name="fake_late.py",
    )
    worker = worker_factory(bootstrap_path=str(late))
    events = []
    handle = _call(worker, "echo", {"value": 1})
    handle.on_progress(events.append)
    assert handle.result(5) == "first"
    assert events == []
    assert _call(worker, "echo", {"value": 2}).result(5) == "second"
    worker.close(wait=False)

    duplicate = _write_fake_bootstrap(
        tmp_path,
        """
hello()
message = recv_obj()
rid = message["request_id"]
send_obj({"type": "result", "request_id": rid, "payload": {"value": 1}})
send_obj({"type": "result", "request_id": rid, "payload": {"value": 2}})
time.sleep(1)
""",
        name="fake_duplicate.py",
    )
    worker = worker_factory(bootstrap_path=str(duplicate))
    handle = _call(worker, "echo", {"value": 1})
    assert handle.result(5) == 1
    assert _wait_until(lambda: not worker.alive)
    assert worker._broken


# ---------------------------------------------------------------------------
# Affinity, detached execution and engine integration
# ---------------------------------------------------------------------------


def test_affinity_pins_state_and_invalidates_on_loss(engine_factory, target, tmp_path):
    engine = engine_factory()
    engine._register_environment_group(
        _target(interpreter=target.python), max_workers=2
    )
    base = _target(interpreter=target.python)
    bump = _target(interpreter=target.python, qualname="bump")
    pid = _target(interpreter=target.python, qualname="pid")
    pids = [engine._submit_environment(pid, {}).result(10) for _ in range(2)]
    assert pids[0] != pids[1]
    first = engine._submit_environment(bump, {"value": 1}, affinity="a").result(10)
    second = engine._submit_environment(bump, {"value": 2}, affinity="a").result(10)
    assert (first, second) == (1, 3)
    with pytest.raises(ValueError):
        engine._submit_environment(bump, {"value": 1}, affinity="a", detached=True)
    crash = _target(interpreter=target.python, qualname="crash")
    marker = str(tmp_path / "affinity-crash.txt")
    with pytest.raises(EnvironmentUnknownOutcome):
        engine._submit_environment(crash, {"marker": marker}, affinity="a").result(10)
    with pytest.raises(EnvironmentAffinityLost):
        engine._submit_environment(bump, {"value": 3}, affinity="a")
    assert engine._submit_environment(base, {"a": 1, "b": 2}).result(10) == 3


def test_detached_and_detach_after_monitoring(engine_factory, target):
    engine = engine_factory()
    base = _target(interpreter=target.python)
    engine._register_environment_group(base, max_workers=1, max_detached_workers=1)
    pid_target = _target(interpreter=target.python, qualname="pid")
    sleep_target = _target(interpreter=target.python, qualname="slow")
    group = engine._environment_groups[("env-1", "gen-1")]
    pid = engine._submit_environment(pid_target, {}).result(10)
    long = engine._submit_environment(sleep_target, {"seconds": 0.4}, detached=True)
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(sleep_target, {"seconds": 0.4}, detached=True)
    assert engine._submit_environment(pid_target, {}).result(10) == pid
    assert long.result(10) == "slept"
    assert _wait_until(lambda: not group._detached)

    long = engine._submit_environment(sleep_target, {"seconds": 0.4}, detach_after=0.05)
    assert _wait_until(lambda: bool(group._detached))
    assert engine._submit_environment(pid_target, {}).result(10) != pid
    assert long.result(10) == "slept"
    assert _wait_until(lambda: not group._detached)


def test_engine_target_validation_registration_and_backend_routing(
    engine_factory, target
):
    engine = engine_factory()
    with pytest.raises(ValueError, match="absolute"):
        _target(interpreter="relative/python")
    with pytest.raises(ValueError, match="schema"):
        _target(interpreter=target.python, schema=[])
    schema = {"type": "object", "properties": {"a": {"type": "integer"}}}
    snapshot = _target(interpreter=target.python, schema=schema)
    schema["properties"]["a"]["type"] = "string"
    assert snapshot.schema["properties"]["a"]["type"] == "integer"
    with pytest.raises(Exception):
        snapshot.module = "changed"

    base = _target(interpreter=target.python)
    with pytest.raises(KeyError):
        engine._submit_environment(base, {"a": 1, "b": 2})
    engine._register_environment_group(base)
    engine._register_environment_group(base)
    other = _target(interpreter="/other/python")
    with pytest.raises(ValueError, match="Cannot retarget"):
        engine._register_environment_group(other)
    mismatched = _target(interpreter="/other/python")
    with pytest.raises(ValueError, match="interpreter"):
        engine._submit_environment(mismatched, {"a": 1, "b": 2})

    handle = engine._submit_environment(base, {"a": 10, "b": 20})
    assert isinstance(handle, EnvironmentExecutionHandle)
    assert handle.result(10) == 30

    def submit_fn(**kwargs):
        return kwargs

    submit_fn._environment_submission = engine._environment_submission_for(base)
    assert engine.process_backend.submit(submit_fn, {"a": 1, "b": 2}).result(10) == 3
    assert engine.thread_backend.submit(submit_fn, {"a": 1, "b": 2}).result(10) == 3
    assert engine.inline_backend.submit(submit_fn, {"a": 1, "b": 2}).result(10) == 3
    assert engine._async_backend.submit(submit_fn, {"a": 1, "b": 2}).result(10) == 3

    from toolregistry._mixins.execution import _with_context

    def accepting_submit(_ctx=None, **kwargs):
        return kwargs

    accepting_submit._accepts_ctx = True
    accepting_submit._environment_submission = submit_fn._environment_submission
    assert _with_context(
        accepting_submit,
        {"a": 1, "b": 2},
        engine.inline_backend,
        engine.process_backend,
        ExecutionContext(),
    ) == {"a": 1, "b": 2}

    engine._remove_environment_group("env-1", "gen-1")
    with pytest.raises(KeyError):
        engine._submit_environment(base, {"a": 1, "b": 2})


def test_close_semantics(worker_factory, target):
    worker = worker_factory()
    assert _call(worker, "add", {"a": 1, "b": 2}).result(10) == 3
    worker.close(wait=True)
    assert not worker.alive
    worker.close(wait=True)

    worker = worker_factory()
    handle = _call(worker, "slow_block", {"seconds": 10})
    _wait_dispatched(handle)
    start = time.monotonic()
    worker.close(wait=False)
    assert time.monotonic() - start < 2
    with pytest.raises(EnvironmentUnknownOutcome):
        handle.result(5)


# ---------------------------------------------------------------------------
# V4 resource budget, lazy startup, idle eviction and elastic bounds
# ---------------------------------------------------------------------------


def test_budget_validation_and_accounting():
    with pytest.raises(ValueError):
        EnvironmentWorkerBudget(max_workers=0)
    with pytest.raises(ValueError):
        EnvironmentWorkerBudget(max_workers=True)
    with pytest.raises(ValueError):
        EnvironmentWorkerBudget(max_workers=2, max_workers_per_environment=0)
    budget = EnvironmentWorkerBudget(max_workers=2, max_workers_per_environment=1)
    assert budget.max_workers == 2
    assert budget.max_workers_per_environment == 1
    assert budget.used_workers == 0
    first = budget.try_acquire("env-a")
    assert first is not None
    assert budget.snapshot() == {
        "max_workers": 2,
        "max_workers_per_environment": 1,
        "used_workers": 1,
        "by_environment": {"env-a": 1},
    }
    assert budget.try_acquire("env-a") is None
    second = budget.try_acquire("env-b")
    assert second is not None
    assert budget.try_acquire("env-c") is None
    assert first.release() is True
    assert first.release() is False
    assert budget.used_workers == 1
    assert budget.used_workers_for_environment("env-a") == 0
    assert second.release() is True
    assert budget.used_workers == 0
    assert EnvironmentWorkerBudget(max_workers=3).max_workers_per_environment == 3


def test_lazy_startup_and_idle_eviction(engine_factory, target):
    engine = engine_factory(max_environment_workers=1)
    base = _target(interpreter=target.python)
    engine._register_environment_group(base, max_workers=1, idle_lease=0.05)
    group = engine._environment_groups[("env-1", "gen-1")]
    assert group.worker_count == 0
    assert group.detached_worker_count == 0
    assert group._sweeper_thread is None
    assert engine.environment_budget.used_workers == 0
    assert group._workers == []

    pid_target = _target(interpreter=target.python, qualname="pid")
    pid = engine._submit_environment(pid_target, {}).result(10)
    assert isinstance(pid, int)
    assert group.worker_count == 1
    assert engine.environment_budget.used_workers == 1
    worker = group._workers[0]
    assert worker.alive
    assert group._sweeper_thread is not None
    assert _wait_until(
        lambda: group.worker_count == 0 and engine.environment_budget.used_workers == 0
    )
    assert not worker.alive

    slow_target = _target(interpreter=target.python, qualname="slow")
    handle = engine._submit_environment(slow_target, {"seconds": 0.3})
    _wait_dispatched(handle)
    active_worker = group._workers[0]
    time.sleep(0.15)
    assert group.worker_count == 1
    assert engine.environment_budget.used_workers == 1
    assert active_worker.alive
    assert handle.result(10) == "slept"
    assert _wait_until(
        lambda: group.worker_count == 0 and engine.environment_budget.used_workers == 0
    )
    assert not active_worker.alive

    with pytest.raises(ValueError, match="idle_lease"):
        engine._register_environment_group(
            _target(env_id="env-bad", interpreter=target.python),
            idle_lease=0,
        )


def test_idle_eviction_preserves_affinity(engine_factory, target):
    engine = engine_factory(max_environment_workers=1)
    base = _target(interpreter=target.python)
    engine._register_environment_group(base, max_workers=1, idle_lease=0.05)
    group = engine._environment_groups[("env-1", "gen-1")]
    bump = _target(interpreter=target.python, qualname="bump")
    assert engine._submit_environment(bump, {"value": 1}, affinity="a").result(10) == 1
    worker = group._workers[0]
    time.sleep(0.15)
    assert group.worker_count == 1
    assert group._affinities["a"] is worker
    assert engine.environment_budget.used_workers == 1
    assert worker.alive
    assert engine._submit_environment(bump, {"value": 2}, affinity="a").result(10) == 3
    assert group._affinities["a"] is worker

    env2 = _target(env_id="env-2", interpreter=target.python)
    engine._register_environment_group(env2, max_workers=1)
    pid_target = _target(env_id="env-2", interpreter=target.python, qualname="pid")
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(pid_target, {})
    assert engine.environment_budget.used_workers == 1
    engine_groups = engine._environment_groups
    assert engine_groups[("env-2", "gen-1")].worker_count == 0


def test_pressure_eviction_reclaims_idle_unleased_worker(engine_factory, target):
    engine = engine_factory(max_environment_workers=1)
    env1 = _target(env_id="env-1", interpreter=target.python)
    engine._register_environment_group(env1, max_workers=1, idle_lease=60.0)
    group1 = engine._environment_groups[("env-1", "gen-1")]
    pid_target1 = _target(env_id="env-1", interpreter=target.python, qualname="pid")
    pid1 = engine._submit_environment(pid_target1, {}).result(10)
    old_worker = group1._workers[0]
    assert engine.environment_budget.used_workers == 1

    env2 = _target(env_id="env-2", interpreter=target.python)
    engine._register_environment_group(env2, max_workers=1)
    group2 = engine._environment_groups[("env-2", "gen-1")]
    pid_target2 = _target(env_id="env-2", interpreter=target.python, qualname="pid")
    pid2 = engine._submit_environment(pid_target2, {}).result(10)
    assert pid2 != pid1
    assert group1.worker_count == 0
    assert group2.worker_count == 1
    assert engine.environment_budget.used_workers == 1
    assert _wait_until(lambda: not old_worker.alive)

    slow_target2 = _target(env_id="env-2", interpreter=target.python, qualname="slow")
    slow = engine._submit_environment(slow_target2, {"seconds": 0.3})
    _wait_dispatched(slow)
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(pid_target1, {})
    assert engine.environment_budget.used_workers == 1
    assert slow.result(10) == "slept"
    assert _wait_until(lambda: group2.idle_worker_count == 1)
    assert engine._submit_environment(pid_target1, {}).result(10) != pid2
    assert group2.worker_count == 0
    assert engine.environment_budget.used_workers == 1


def test_global_contention_rejects_or_waits_by_queue_timeout(engine_factory, target):
    engine = engine_factory(max_environment_workers=2)
    groups = {}
    slow_targets = {}
    for env_id in ("env-1", "env-2", "env-3"):
        base = _target(env_id=env_id, interpreter=target.python)
        engine._register_environment_group(base, max_workers=1)
        groups[env_id] = engine._environment_groups[(env_id, "gen-1")]
        slow_targets[env_id] = _target(
            env_id=env_id, interpreter=target.python, qualname="slow"
        )
    first = engine._submit_environment(slow_targets["env-1"], {"seconds": 0.4})
    second = engine._submit_environment(slow_targets["env-2"], {"seconds": 0.4})
    _wait_dispatched(first)
    _wait_dispatched(second)
    assert engine.environment_budget.used_workers == 2
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(slow_targets["env-3"], {"seconds": 0.4})
    with pytest.raises(TimeoutError, match="queue deadline"):
        engine._submit_environment(
            slow_targets["env-3"], {"seconds": 0.4}, queue_timeout=0.05
        )
    assert engine.environment_budget.used_workers == 2
    assert groups["env-3"].worker_count == 0
    third = engine._submit_environment(
        slow_targets["env-3"], {"seconds": 0.2}, queue_timeout=5.0
    )
    assert engine.environment_budget.used_workers <= 2
    assert third.result(10) == "slept"
    assert first.result(10) == "slept"
    assert second.result(10) == "slept"
    assert groups["env-3"].worker_count == 1
    assert engine.environment_budget.used_workers <= 2


def test_per_environment_cap_across_generations(engine_factory, target):
    engine = engine_factory(
        max_environment_workers=4, max_environment_workers_per_environment=1
    )
    gen1 = _target(env_id="env-1", gen_id="gen-1", interpreter=target.python)
    gen2 = _target(env_id="env-1", gen_id="gen-2", interpreter=target.python)
    other = _target(env_id="env-2", gen_id="gen-1", interpreter=target.python)
    for base in (gen1, gen2, other):
        engine._register_environment_group(base, max_workers=1)
    slow_gen1 = _target(
        env_id="env-1", gen_id="gen-1", interpreter=target.python, qualname="slow"
    )
    slow_gen2 = _target(
        env_id="env-1", gen_id="gen-2", interpreter=target.python, qualname="slow"
    )
    slow_other = _target(
        env_id="env-2", gen_id="gen-1", interpreter=target.python, qualname="slow"
    )
    first = engine._submit_environment(slow_gen1, {"seconds": 0.4})
    _wait_dispatched(first)
    assert engine.environment_budget.used_workers_for_environment("env-1") == 1
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(slow_gen2, {"seconds": 0.4})
    other_handle = engine._submit_environment(slow_other, {"seconds": 0.4})
    _wait_dispatched(other_handle)
    assert engine.environment_budget.used_workers == 2
    assert first.result(10) == "slept"
    assert _wait_until(
        lambda: engine._environment_groups[("env-1", "gen-1")].idle_worker_count == 1
    )
    second = engine._submit_environment(slow_gen2, {"seconds": 0.2})
    assert second.result(10) == "slept"
    assert engine.environment_budget.snapshot()["by_environment"] == {
        "env-1": 1,
        "env-2": 1,
    }
    assert engine._environment_groups[("env-1", "gen-1")].worker_count == 0
    assert engine._environment_groups[("env-2", "gen-1")].worker_count == 1
    assert other_handle.result(10) == "slept"


def test_local_pool_caps_and_queues_on_existing_workers(engine_factory, target):
    engine = engine_factory(max_environment_workers=8)
    base = _target(env_id="env-1", interpreter=target.python)
    engine._register_environment_group(base, max_workers=2)
    group = engine._environment_groups[("env-1", "gen-1")]
    slow_pid = _target(env_id="env-1", interpreter=target.python, qualname="slow_pid")
    handles = [
        engine._submit_environment(slow_pid, {"seconds": 0.25}) for _ in range(2)
    ]
    _wait_dispatched(handles[0])
    _wait_dispatched(handles[1])
    assert group.worker_count == 2
    assert engine.environment_budget.used_workers == 2
    pids = {handle.result(10) for handle in handles}
    assert len(pids) == 2
    queued = [engine._submit_environment(slow_pid, {"seconds": 0.2}) for _ in range(4)]
    assert group.worker_count == 2
    assert engine.environment_budget.used_workers == 2
    queued_pids = {handle.result(10) for handle in queued}
    assert queued_pids <= pids

    single = _target(env_id="env-2", interpreter=target.python)
    engine._register_environment_group(single, max_workers=1)
    single_group = engine._environment_groups[("env-2", "gen-1")]
    slow_pid_single = _target(
        env_id="env-2", interpreter=target.python, qualname="slow_pid"
    )
    first = engine._submit_environment(slow_pid_single, {"seconds": 0.25})
    _wait_dispatched(first)
    second = engine._submit_environment(slow_pid_single, {"seconds": 0.05})
    assert single_group.worker_count == 1
    assert engine.environment_budget.used_workers == 3
    assert first.result(10) == second.result(10)


def test_detached_elastic_capacity_bounded_by_global_budget(engine_factory, target):
    engine = engine_factory(max_environment_workers=2)
    base = _target(env_id="env-1", interpreter=target.python)
    engine._register_environment_group(base, max_workers=1, max_detached_workers=2)
    group = engine._environment_groups[("env-1", "gen-1")]
    pid_target = _target(env_id="env-1", interpreter=target.python, qualname="pid")
    slow_target = _target(env_id="env-1", interpreter=target.python, qualname="slow")
    assert isinstance(engine._submit_environment(pid_target, {}).result(10), int)
    assert group.worker_count == 1
    first = engine._submit_environment(slow_target, {"seconds": 0.4}, detached=True)
    assert engine.environment_budget.used_workers == 2
    assert group.detached_worker_count == 1
    assert group.worker_count == 1
    second = engine._submit_environment(slow_target, {"seconds": 0.4}, detached=True)
    assert engine.environment_budget.used_workers == 2
    assert group.detached_worker_count == 2
    assert group.worker_count == 0
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(slow_target, {"seconds": 0.4}, detached=True)
    assert engine.environment_budget.used_workers == 2
    assert first.result(10) == "slept"
    assert second.result(10) == "slept"
    assert _wait_until(
        lambda: (
            group.detached_worker_count == 0
            and engine.environment_budget.used_workers == 0
        )
    )

    normal = engine._submit_environment(slow_target, {"seconds": 0.4})
    _wait_dispatched(normal)
    detached = engine._submit_environment(slow_target, {"seconds": 0.4}, detached=True)
    assert engine.environment_budget.used_workers == 2
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(slow_target, {"seconds": 0.4}, detached=True)
    assert engine.environment_budget.used_workers == 2
    assert normal.result(10) == "slept"
    assert detached.result(10) == "slept"
    assert _wait_until(
        lambda: (
            group.detached_worker_count == 0
            and engine.environment_budget.used_workers == 1
        )
    )


def test_detach_after_replacement_accounted_against_global_budget(
    engine_factory, target
):
    engine = engine_factory(max_environment_workers=2)
    env1 = _target(env_id="env-1", interpreter=target.python)
    env2 = _target(env_id="env-2", interpreter=target.python)
    engine._register_environment_group(env1, max_workers=1, max_detached_workers=1)
    engine._register_environment_group(env2, max_workers=1)
    group1 = engine._environment_groups[("env-1", "gen-1")]
    slow1 = _target(env_id="env-1", interpreter=target.python, qualname="slow")
    slow2 = _target(env_id="env-2", interpreter=target.python, qualname="slow")
    pid1 = _target(env_id="env-1", interpreter=target.python, qualname="pid")
    first = engine._submit_environment(slow1, {"seconds": 0.8}, detach_after=0.05)
    second = engine._submit_environment(slow2, {"seconds": 0.8})
    _wait_dispatched(second)
    assert _wait_until(lambda: bool(group1._detached))
    assert group1.worker_count == 0
    assert engine.environment_budget.used_workers == 2
    with pytest.raises(EnvironmentQueueFull):
        engine._submit_environment(pid1, {})
    assert engine.environment_budget.used_workers == 2
    assert group1.worker_count == 0
    assert first.result(10) == "slept"
    assert second.result(10) == "slept"
    assert _wait_until(
        lambda: not group1._detached and engine.environment_budget.used_workers == 1
    )
    assert isinstance(engine._submit_environment(pid1, {}).result(10), int)
    assert engine.environment_budget.used_workers <= 2


def test_broken_worker_accounting_replacement_and_reclaim(
    engine_factory, target, tmp_path
):
    engine = engine_factory(max_environment_workers=1)
    env1 = _target(env_id="env-1", interpreter=target.python)
    engine._register_environment_group(env1, max_workers=1, cancel_grace=0.2)
    group1 = engine._environment_groups[("env-1", "gen-1")]
    pid1 = _target(env_id="env-1", interpreter=target.python, qualname="pid")
    crash1 = _target(env_id="env-1", interpreter=target.python, qualname="crash")
    first_pid = engine._submit_environment(pid1, {}).result(10)
    marker = str(tmp_path / "v4-crash.txt")
    with pytest.raises(EnvironmentUnknownOutcome):
        engine._submit_environment(crash1, {"marker": marker}).result(10)
    assert engine.environment_budget.used_workers == 1
    assert group1.worker_count == 1
    broken_worker = group1._workers[0]
    assert not broken_worker.is_usable()

    env2 = _target(env_id="env-2", interpreter=target.python)
    engine._register_environment_group(env2, max_workers=1)
    group2 = engine._environment_groups[("env-2", "gen-1")]
    pid2 = _target(env_id="env-2", interpreter=target.python, qualname="pid")
    second_pid = engine._submit_environment(pid2, {}).result(10)
    assert second_pid != first_pid
    assert group1.worker_count == 0
    assert group2.worker_count == 1
    assert engine.environment_budget.used_workers == 1
    assert _wait_until(lambda: not broken_worker.alive)

    third_pid = engine._submit_environment(pid1, {}).result(10)
    assert third_pid != second_pid
    assert group1.worker_count == 1
    assert group2.worker_count == 0
    assert engine.environment_budget.used_workers == 1

    replacement = engine_factory(max_environment_workers=1)
    replacement._register_environment_group(env1, max_workers=1, cancel_grace=0.2)
    rgroup = replacement._environment_groups[("env-1", "gen-1")]
    first_pid = replacement._submit_environment(pid1, {}).result(10)
    with pytest.raises(EnvironmentUnknownOutcome):
        replacement._submit_environment(
            crash1, {"marker": str(tmp_path / "v4-crash-2.txt")}
        ).result(10)
    assert replacement.environment_budget.used_workers == 1
    add = _target(env_id="env-1", interpreter=target.python, qualname="add")
    assert replacement._submit_environment(add, {"a": 1, "b": 2}).result(10) == 3
    assert replacement.environment_budget.used_workers == 1
    assert rgroup.worker_count == 1
    new_pid = replacement._submit_environment(pid1, {}).result(10)
    assert new_pid != first_pid


def test_shutdown_and_group_removal_release_budget(engine_factory, target):
    engine = engine_factory(max_environment_workers=2)
    env1 = _target(env_id="env-1", interpreter=target.python)
    engine._register_environment_group(env1, max_workers=1, max_detached_workers=1)
    pid1 = _target(env_id="env-1", interpreter=target.python, qualname="pid")
    slow1 = _target(env_id="env-1", interpreter=target.python, qualname="slow")
    assert isinstance(engine._submit_environment(pid1, {}).result(10), int)
    detached = engine._submit_environment(slow1, {"seconds": 0.4}, detached=True)
    _wait_dispatched(detached)
    assert engine.environment_budget.used_workers == 2
    engine._remove_environment_group("env-1", "gen-1", wait=False)
    assert engine.environment_budget.used_workers == 0
    assert engine.environment_budget.snapshot()["by_environment"] == {}
    with pytest.raises(EnvironmentUnknownOutcome):
        detached.result(5)
    with pytest.raises(KeyError):
        engine._submit_environment(pid1, {})

    env2 = _target(env_id="env-2", interpreter=target.python)
    engine._register_environment_group(env2, max_workers=1)
    group2 = engine._environment_groups[("env-2", "gen-1")]
    pid2 = _target(env_id="env-2", interpreter=target.python, qualname="pid")
    assert isinstance(engine._submit_environment(pid2, {}).result(10), int)
    assert engine.environment_budget.used_workers == 1
    engine.shutdown(wait=False)
    assert engine.environment_budget.used_workers == 0
    assert group2.worker_count == 0
    assert group2.detached_worker_count == 0
    assert isinstance(engine._submit_environment(pid2, {}).result(10), int)
    assert engine.environment_budget.used_workers == 1

"""Benchmark environment workers against embedded/thread/process baselines.

The script collects, on one host, cold start latency, warm IPC round-trip
latency, payload throughput, concurrency scaling, process-tree RSS/PSS memory,
and many-installed-environment versus many-resident-worker behavior.  It
compares Core's environment worker boundary (lazy start, bounded global
capacity, idle eviction) with embedded direct calls, thread/process backends,
and the resident direct-IPC baseline.

No performance pass/fail thresholds are applied: only deterministic
correctness checks gate the exit status.  ``collect --quick`` performs a
unit-free, CI-safe smoke collection with tiny samples and temporary venvs.

Typical benchmark-host invocation::

    python scripts/dev/bench_environment.py collect \\
        --src /path/to/toolregistry \\
        --rounds 3 --cpu 22 \\
        --output /tmp/tr-env-bench.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import venv
from pathlib import Path
from typing import Any

TARGET_MODULE = "bench_env_target.tools"
MI_BYTES = 1024 * 1024

_TARGET_SOURCE = '''"""Installed target-environment benchmark package."""

import time

ENV_NAME = "__ENV_NAME__"


def env_id() -> str:
    return ENV_NAME


def echo(value: int) -> int:
    return value


def echo_payload(payload: str) -> str:
    return payload


def sink(payload: str) -> int:
    return len(payload)


def source(size: int) -> str:
    return "x" * size


def sleep_seconds(seconds: float) -> str:
    time.sleep(seconds)
    return ENV_NAME
'''

SECTION_ORDER = (
    "cold",
    "warm_payload",
    "concurrency",
    "many_envs",
    "memory_embedded",
    "memory_thread",
    "memory_process",
    "memory_resident",
    "memory_env_capacity",
    "memory_env_all",
)

_PAYLOAD_CASES = (
    ("echo_64B", "echo_payload", 64, 120, "echo"),
    ("echo_64KiB", "echo_payload", 64 * 1024, 60, "echo"),
    ("echo_1MiB", "echo_payload", MI_BYTES, 40, "echo"),
    ("send_1MiB", "sink", MI_BYTES, 40, "send"),
    ("recv_1MiB", "source", MI_BYTES, 40, "recv"),
)


# ---------------------------------------------------------------------------
# Embedded baseline callables (picklable by cloudpickle in spawn workers)
# ---------------------------------------------------------------------------


def _embedded_echo(value: int = 0) -> int:
    return value


def _embedded_echo_payload(payload: str) -> str:
    return payload


def _embedded_sink(payload: str) -> int:
    return len(payload)


def _embedded_source(size: int) -> str:
    return "x" * size


def _embedded_sleep(seconds: float) -> str:
    time.sleep(seconds)
    return "done"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


# ---------------------------------------------------------------------------
# Statistics and timing helpers
# ---------------------------------------------------------------------------


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = (len(ordered) - 1) * p / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] * (hi - k) + ordered[hi] * (k - lo)


def _round_samples(samples_ms: list[float]) -> list[float]:
    return [round(value, 6) for value in samples_ms]


def _summarize_samples(samples_ms: list[float]) -> dict[str, Any]:
    clean = _round_samples(samples_ms)
    return {
        "n": len(clean),
        "p50_ms": round(_percentile(clean, 50), 6),
        "p95_ms": round(_percentile(clean, 95), 6),
        "p99_ms": round(_percentile(clean, 99), 6),
        "min_ms": round(min(clean), 6) if clean else 0.0,
        "max_ms": round(max(clean), 6) if clean else 0.0,
        "samples_ms": clean,
    }


def _summarize_latency(
    samples_ms: list[float], elapsed_s: float | None = None
) -> dict[str, Any]:
    summary = _summarize_samples(samples_ms)
    if elapsed_s is None:
        elapsed_s = sum(samples_ms) / 1000.0
    summary["elapsed_s"] = round(elapsed_s, 6)
    summary["ops_s"] = round(len(samples_ms) / elapsed_s if elapsed_s > 0 else 0.0, 3)
    return summary


def _benchmark_warm(
    submit: Any,
    verify: Any,
    samples: int,
    *,
    warmup: int = 20,
) -> dict[str, Any]:
    for _ in range(warmup):
        verify(submit())
    latencies_ms: list[float] = []
    started = time.perf_counter()
    for _ in range(samples):
        t0 = time.perf_counter_ns()
        result = submit()
        latencies_ms.append((time.perf_counter_ns() - t0) / 1e6)
        verify(result)
    elapsed = time.perf_counter() - started
    return _summarize_latency(latencies_ms, elapsed)


def _benchmark_payload_case(
    submit: Any,
    *,
    size: int,
    count: int,
    exchange: str,
    warmup: int,
) -> dict[str, Any]:
    payload = "x" * size
    expected_digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def check(result: Any) -> None:
        if exchange == "send":
            _require(result == size, f"expected {size!r}, got {result!r}")
        else:
            _require(
                isinstance(result, str) and result == payload,
                f"payload mismatch of length {size}",
            )

    for _ in range(warmup):
        check(submit(payload))
    latencies_ms: list[float] = []
    last_result: Any = None
    started = time.perf_counter()
    for _ in range(count):
        t0 = time.perf_counter_ns()
        result = submit(payload)
        latencies_ms.append((time.perf_counter_ns() - t0) / 1e6)
        last_result = result
        check(result)
    elapsed = time.perf_counter() - started
    summary = _summarize_latency(latencies_ms, elapsed)
    digest = None
    if isinstance(last_result, str):
        digest = hashlib.sha256(last_result.encode("utf-8")).hexdigest()
    bytes_exchanged = size * (2 if exchange == "echo" else 1)
    p50_ms = summary["p50_ms"]
    p95_ms = summary["p95_ms"]
    summary.update(
        {
            "payload_bytes": size,
            "bytes_exchanged_per_call": bytes_exchanged,
            "p50_calls_s": round(1000.0 / p50_ms, 3) if p50_ms > 0 else 0.0,
            "p95_calls_s": round(1000.0 / p95_ms, 3) if p95_ms > 0 else 0.0,
            "p50_mib_s": (
                round(bytes_exchanged / (p50_ms / 1000.0) / MI_BYTES, 3)
                if p50_ms > 0
                else 0.0
            ),
            "p95_mib_s": (
                round(bytes_exchanged / (p95_ms / 1000.0) / MI_BYTES, 3)
                if p95_ms > 0
                else 0.0
            ),
            "avg_mib_s": (
                round(bytes_exchanged * count / elapsed / MI_BYTES, 3)
                if elapsed > 0
                else 0.0
            ),
            "digest": digest,
            "digest_matches": digest == expected_digest
            if exchange in ("echo", "recv")
            else None,
        }
    )
    return summary


def _run_parallel(
    submit: Any,
    *,
    tasks: int,
    clients: int,
    verify: Any,
    monitor: Any = None,
) -> dict[str, Any]:
    latencies_ms: list[float] = []
    lock = threading.Lock()
    start_event = threading.Event()

    def run_task() -> None:
        start_event.wait()
        t0 = time.perf_counter_ns()
        result = submit()
        duration_ms = (time.perf_counter_ns() - t0) / 1e6
        verify(result)
        with lock:
            latencies_ms.append(duration_ms)

    peak = {} if monitor is not None else None
    stop_monitor = threading.Event()
    monitor_thread: threading.Thread | None = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as pool:
        futures = [pool.submit(run_task) for _ in range(tasks)]
        if monitor is not None:
            assert peak is not None

            def watch() -> None:
                while not stop_monitor.is_set():
                    monitor(peak)
                    time.sleep(0.005)
                monitor(peak)

            monitor_thread = threading.Thread(target=watch, daemon=True)
            monitor_thread.start()
        started = time.perf_counter()
        start_event.set()
        try:
            for future in futures:
                future.result()
            elapsed = time.perf_counter() - started
        finally:
            if monitor_thread is not None:
                stop_monitor.set()
                monitor_thread.join(timeout=2.0)
    summary = _summarize_latency(latencies_ms, elapsed)
    if peak is not None:
        summary["monitor"] = dict(peak)
    return summary


# ---------------------------------------------------------------------------
# Linux /proc process-tree memory helpers
# ---------------------------------------------------------------------------


def _read_status(pid: int) -> dict[str, int] | None:
    try:
        text = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
    except OSError:
        return None
    values: dict[str, int] = {}
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            values["rss_kb"] = int(line.split()[1])
        elif line.startswith("VmHWM:"):
            values["hwm_kb"] = int(line.split()[1])
        elif line.startswith("Threads:"):
            values["threads"] = int(line.split()[1])
    return values


def _read_pss_kb(pid: int) -> int | None:
    try:
        text = Path(f"/proc/{pid}/smaps_rollup").read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1])
    return None


def _children_pids(pid: int) -> list[int]:
    children: set[int] = set()
    task_root = Path(f"/proc/{pid}/task")
    found_children_file = False
    try:
        tasks = list(task_root.iterdir())
    except OSError:
        tasks = []
    for task in tasks:
        try:
            text = (task / "children").read_text()
        except OSError:
            continue
        found_children_file = True
        for token in text.split():
            try:
                children.add(int(token))
            except ValueError:
                continue
    if found_children_file:
        return sorted(children)
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
        except OSError:
            continue
        closing = stat.rfind(")")
        if closing < 0:
            continue
        fields = stat[closing + 2 :].split()
        if len(fields) >= 2 and fields[1] == str(pid):
            children.add(int(entry.name))
    return sorted(children)


def _cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()


def _is_resource_tracker(text: str) -> bool:
    return "multiprocessing.resource_tracker" in text


def _is_forkserver(text: str) -> bool:
    return "multiprocessing.forkserver" in text


def _descendant_pairs(root: int | None = None) -> list[tuple[int, int]]:
    start = os.getpid() if root is None else root
    seen = {start}
    order: list[tuple[int, int]] = []
    queue = [start]
    while queue:
        current = queue.pop()
        for child in _children_pids(current):
            if child in seen:
                continue
            seen.add(child)
            order.append((child, current))
            queue.append(child)
    return order


def _descendant_pids(root: int | None = None) -> list[int]:
    return [pid for pid, _parent in _descendant_pairs(root)]


def _count_descendant_children() -> int:
    return len(_descendant_pids())


def _count_env_worker_processes() -> int:
    count = 0
    for pid in _descendant_pids():
        if "_environment_worker.py" in _cmdline(pid):
            count += 1
    return count


def _process_tree_memory() -> dict[str, Any]:
    root_status = _read_status(os.getpid()) or {}
    root_pss = _read_pss_kb(os.getpid())
    children: list[dict[str, Any]] = []
    for pid, parent in _descendant_pairs():
        status = _read_status(pid)
        if status is None:
            continue
        pss = _read_pss_kb(pid)
        cmdline = _cmdline(pid)
        entry: dict[str, Any] = {
            "pid": pid,
            "rss_mib": round(status.get("rss_kb", 0) / 1024.0, 3),
            "pss_mib": round(pss / 1024.0, 3) if pss is not None else None,
            "threads": status.get("threads", 0),
            "resource_tracker": _is_resource_tracker(cmdline),
            "forkserver": (not _is_resource_tracker(cmdline))
            and _is_forkserver(cmdline)
            and parent == os.getpid(),
            "command": cmdline[:160],
        }
        children.append(entry)
    workers = [
        entry
        for entry in children
        if not entry["resource_tracker"] and not entry["forkserver"]
    ]
    trackers = [entry for entry in children if entry["resource_tracker"]]
    forkservers = [entry for entry in children if entry["forkserver"]]

    def _sum(items: list[dict[str, Any]], key: str) -> float | None:
        present = [item[key] for item in items if item.get(key) is not None]
        if not present:
            return None
        return round(sum(present), 3)

    host_rss_mib = round(root_status.get("rss_kb", 0) / 1024.0, 3)
    host_pss_mib = round(root_pss / 1024.0, 3) if root_pss is not None else None
    children_rss = round(sum(item["rss_mib"] for item in children), 3)
    workers_rss = round(sum(item["rss_mib"] for item in workers), 3)
    children_pss = _sum(children, "pss_mib")
    workers_pss = _sum(workers, "pss_mib")
    total_rss = round(host_rss_mib + children_rss, 3)
    total_pss = (
        round(host_pss_mib + children_pss, 3)
        if host_pss_mib is not None and children_pss is not None
        else None
    )
    return {
        "host_rss_mib": host_rss_mib,
        "host_hwm_mib": round(root_status.get("hwm_kb", 0) / 1024.0, 3),
        "host_pss_mib": host_pss_mib,
        "host_threads": root_status.get("threads", 0),
        "child_count": len(children),
        "worker_count": len(workers),
        "resource_tracker_count": len(trackers),
        "forkserver_count": len(forkservers),
        "children_rss_mib": children_rss,
        "workers_rss_mib": workers_rss,
        "children_pss_mib": children_pss,
        "workers_pss_mib": workers_pss,
        "total_rss_mib": total_rss,
        "total_pss_mib": total_pss,
        "children": children,
    }


def _memory_metrics(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    workers = after["worker_count"]
    per_worker_rss = round(after["workers_rss_mib"] / workers, 3) if workers else 0.0
    per_worker_pss = (
        round(after["workers_pss_mib"] / workers, 3)
        if workers and after["workers_pss_mib"] is not None
        else None
    )
    return {
        "before_host_rss_mib": before["host_rss_mib"],
        "after_host_rss_mib": after["host_rss_mib"],
        "host_delta_rss_mib": round(after["host_rss_mib"] - before["host_rss_mib"], 3),
        "host_hwm_mib": after["host_hwm_mib"],
        "host_pss_mib": after["host_pss_mib"],
        "host_threads": after["host_threads"],
        "child_count": after["child_count"],
        "worker_count": workers,
        "resource_tracker_count": after["resource_tracker_count"],
        "forkserver_count": after["forkserver_count"],
        "children_rss_mib": after["children_rss_mib"],
        "workers_rss_mib": after["workers_rss_mib"],
        "children_pss_mib": after["children_pss_mib"],
        "workers_pss_mib": after["workers_pss_mib"],
        "per_worker_rss_mib": per_worker_rss,
        "per_worker_pss_mib": per_worker_pss,
        "total_rss_mib": after["total_rss_mib"],
        "total_pss_mib": after["total_pss_mib"],
        "children": after["children"],
    }


# ---------------------------------------------------------------------------
# Target environment and worker-boundary helpers
# ---------------------------------------------------------------------------


def _interpreter(env_root: Path, index: int) -> str:
    # Keep the venv symlink path absolute; never resolve the python symlink.
    return str(env_root / f"env-{index:02d}" / "bin" / "python")


def _target(
    interpreter: str,
    environment_id: str,
    generation_id: str,
    qualname: str,
) -> Any:
    from toolregistry.executor._environment_worker import EnvironmentTarget

    return EnvironmentTarget(
        environment_id=environment_id,
        generation_id=generation_id,
        interpreter=interpreter,
        source_id=f"src_{environment_id}",
        module=TARGET_MODULE,
        qualname=qualname,
        schema={"type": "object"},
        tool_id=f"tool_{environment_id}_{qualname}",
    )


def _make_resident_backend(max_workers: int = 1) -> Any:
    from toolregistry.executor._resident_worker import (
        _DirectResidentWorkerBackend,
    )

    return _DirectResidentWorkerBackend(
        {
            "echo": _embedded_echo,
            "echo_payload": _embedded_echo_payload,
            "sink": _embedded_sink,
            "source": _embedded_source,
            "sleep": _embedded_sleep,
            "sleep_seconds": _embedded_sleep,
        },
        max_workers,
    )


def _env_verify(value: Any, expected: Any) -> None:
    _require(value == expected, f"expected {expected!r}, got {value!r}")


# ---------------------------------------------------------------------------
# Worker sections
# ---------------------------------------------------------------------------


def _section_cold(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry import ToolRegistry
    from toolregistry.api import ExecutionEngine
    from toolregistry.environment import (
        discover,
        register_discovered_tools,
        select_tools,
    )
    from toolregistry.executor._environment_worker import EnvironmentWorker

    env_root = Path(args.env_root).resolve()
    interpreter = _interpreter(env_root, 0)
    n_cold = args.n_cold
    n_backend = max(1, min(5, n_cold))
    metrics: dict[str, Any] = {}
    checks: dict[str, bool] = {}

    # Process first call while the host is still single-threaded.
    samples: list[float] = []
    ok = True
    for _ in range(n_backend):
        engine = ExecutionEngine(max_processes=1)
        try:
            t0 = time.perf_counter_ns()
            value = engine.process_backend.submit(_embedded_echo, {"value": 42}).result(
                120
            )
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = ok and value == 42
        finally:
            engine.shutdown(wait=True)
    metrics["process_first_call_ms"] = _summarize_samples(samples)
    checks["process_first_call"] = ok

    # Thread backend first call (cold pool creation).
    samples = []
    ok = True
    for _ in range(n_backend):
        engine = ExecutionEngine(max_threads=1)
        try:
            t0 = time.perf_counter_ns()
            value = engine.thread_backend.submit(_embedded_echo, {"value": 42}).result(
                30
            )
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = ok and value == 42
        finally:
            engine.shutdown(wait=True)
    metrics["thread_first_call_ms"] = _summarize_samples(samples)
    checks["thread_first_call"] = ok

    # Resident direct-IPC first call (spawn + cloudpickle tool snapshot).
    samples = []
    ok = True
    for _ in range(n_backend):
        backend = _make_resident_backend(1)
        try:
            t0 = time.perf_counter_ns()
            value = backend._submit_registered("echo", {"value": 42}).result(60)
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = ok and value == 42
        finally:
            backend.shutdown(wait=True)
    metrics["resident_first_call_ms"] = _summarize_samples(samples)
    checks["resident_first_call"] = ok

    # Environment worker handshake only.
    required_caps = {"call", "cancel", "discover"}
    samples = []
    ok = True
    for index in range(n_cold):
        generation = f"cold-handshake-{index}"
        worker = EnvironmentWorker(interpreter, generation_id=generation)
        try:
            t0 = time.perf_counter_ns()
            hello = worker.start()
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = (
                ok
                and hello.get("protocol") == 1
                and hello.get("generation") == generation
                and isinstance(hello.get("python_version"), str)
                and isinstance(hello.get("prefix"), str)
                and required_caps.issubset(set(hello.get("capabilities", ())))
            )
        finally:
            worker.close(wait=True)
    metrics["environment_handshake_ms"] = _summarize_samples(samples)
    checks["environment_handshake"] = ok

    # Environment worker first call: lazy start + handshake + module import + call.
    samples = []
    ok = True
    for index in range(n_cold):
        engine = ExecutionEngine(max_environment_workers=1)
        try:
            target = _target(interpreter, "cold-env", f"cold-call-{index}", "echo")
            engine._register_environment_group(target, max_workers=1)
            t0 = time.perf_counter_ns()
            value = engine._submit_environment(target, {"value": index}).result(120)
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = ok and value == index
        finally:
            engine.shutdown(wait=True)
    metrics["environment_first_call_ms"] = _summarize_samples(samples)
    checks["environment_first_call"] = ok

    # Discovery: cold (start + discovery) and warm request on one worker.
    samples = []
    warm_samples: list[float] = []
    ok = True
    for index in range(n_cold):
        worker = EnvironmentWorker(interpreter, generation_id=f"cold-discover-{index}")
        try:
            t0 = time.perf_counter_ns()
            result = discover(worker, TARGET_MODULE, selection=["env_id", "echo"])
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            names = {tool.name for tool in result.tools}
            ok = ok and {"env_id", "echo"}.issubset(names)
            t1 = time.perf_counter_ns()
            discover(worker, TARGET_MODULE, selection=["env_id", "echo"])
            warm_samples.append((time.perf_counter_ns() - t1) / 1e6)
        finally:
            worker.close(wait=True)
    metrics["environment_first_discover_ms"] = _summarize_samples(samples)
    metrics["environment_warm_discover_ms"] = _summarize_samples(warm_samples)
    checks["environment_discover"] = ok

    # Host-side registration (descriptors discovered once outside timing).
    worker = EnvironmentWorker(interpreter, generation_id="cold-reg-discovery")
    try:
        result = discover(worker, TARGET_MODULE, selection=["echo", "env_id"])
        tools = select_tools(result)
    finally:
        worker.close(wait=True)
    samples = []
    ok = True
    for index in range(n_backend):
        engine = ExecutionEngine(max_environment_workers=1)
        registry = ToolRegistry(engine=engine)
        try:
            t0 = time.perf_counter_ns()
            registered = register_discovered_tools(
                registry,
                engine,
                tools,
                environment_id="cold-reg-env",
                generation_id=f"cold-reg-gen-{index}",
                interpreter=interpreter,
                module=TARGET_MODULE,
            )
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = ok and len(registered) == 2
        finally:
            engine.shutdown(wait=True)
    metrics["registration_ms"] = _summarize_samples(samples)
    checks["registration"] = ok

    # First call through the public V2 registration/registry path.
    samples = []
    ok = True
    for index in range(n_backend):
        engine = ExecutionEngine(max_environment_workers=1)
        registry = ToolRegistry(engine=engine)
        try:
            register_discovered_tools(
                registry,
                engine,
                tools,
                environment_id="cold-reg-call-env",
                generation_id=f"cold-reg-call-gen-{index}",
                interpreter=interpreter,
                module=TARGET_MODULE,
            )
            tool = registry.get_tool("echo")
            assert tool is not None
            t0 = time.perf_counter_ns()
            value = tool.callable.call_sync(value=index)
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            ok = ok and value == index
        finally:
            engine.shutdown(wait=True)
    metrics["registered_first_call_ms"] = _summarize_samples(samples)
    checks["registered_first_call"] = ok

    return {"metrics": metrics, "checks": checks}


def _section_warm_payload(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    env_root = Path(args.env_root).resolve()
    interpreter = _interpreter(env_root, 0)
    samples = args.n_warm
    quick = args.quick
    warmup = 2 if quick else 30
    payload_warmup = 1 if quick else 2
    metrics: dict[str, Any] = {}
    checks: dict[str, bool] = {}
    warm: dict[str, Any] = {}

    warm["embedded_direct_echo"] = _benchmark_warm(
        lambda: _embedded_echo(42),
        lambda value: _env_verify(value, 42),
        samples,
        warmup=warmup,
    )
    checks["warm_embedded_direct"] = warm["embedded_direct_echo"]["n"] == samples

    engine_process = ExecutionEngine(max_processes=1)
    backend_resident = _make_resident_backend(1)
    engine_thread = ExecutionEngine(max_threads=2)
    engine_env = ExecutionEngine(max_environment_workers=1)
    try:
        # Process backend pool is created before threads exist (fork path).
        warm["process_backend_echo"] = _benchmark_warm(
            lambda: engine_process.process_backend.submit(
                _embedded_echo, {"value": 42}
            ).result(120),
            lambda value: _env_verify(value, 42),
            samples,
            warmup=max(1, min(5, samples)),
        )
        checks["warm_process_backend"] = warm["process_backend_echo"]["n"] == samples

        warm["thread_backend_echo"] = _benchmark_warm(
            lambda: engine_thread.thread_backend.submit(
                _embedded_echo, {"value": 42}
            ).result(30),
            lambda value: _env_verify(value, 42),
            samples,
            warmup=warmup,
        )
        checks["warm_thread_backend"] = warm["thread_backend_echo"]["n"] == samples

        warm["resident_direct_echo"] = _benchmark_warm(
            lambda: backend_resident._submit_registered("echo", {"value": 42}).result(
                30
            ),
            lambda value: _env_verify(value, 42),
            samples,
            warmup=warmup,
        )
        checks["warm_resident_direct"] = warm["resident_direct_echo"]["n"] == samples

        target = _target(interpreter, "warm-env", "warm-gen", "echo")
        engine_env._register_environment_group(target, max_workers=1)
        warm["environment_echo"] = _benchmark_warm(
            lambda: engine_env._submit_environment(target, {"value": 42}).result(120),
            lambda value: _env_verify(value, 42),
            samples,
            warmup=warmup,
        )
        checks["warm_environment"] = warm["environment_echo"]["n"] == samples

        payload_metrics: dict[str, dict[str, Any]] = {
            "environment": {},
            "resident_direct": {},
            "process_backend": {},
        }

        for case_name, qualname, size, default_count, exchange in _PAYLOAD_CASES:
            count = 1 if quick else default_count
            target_case = _target(interpreter, "warm-env", "warm-gen", qualname)

            def env_submit(
                payload: str,
                target: Any = target_case,
                qname: str = qualname,
            ) -> Any:
                arguments = (
                    {"size": len(payload)}
                    if qname == "source"
                    else {"payload": payload}
                )
                return engine_env._submit_environment(target, arguments).result(180)

            def resident_submit(payload: str, qname: str = qualname) -> Any:
                tool_name = "echo_payload" if qname == "echo_payload" else qname
                arguments = (
                    {"size": len(payload)}
                    if qname == "source"
                    else {"payload": payload}
                )
                return backend_resident._submit_registered(tool_name, arguments).result(
                    120
                )

            def process_submit(payload: str, qname: str = qualname) -> Any:
                if qname == "sink":
                    fn = _embedded_sink
                elif qname == "source":
                    fn = _embedded_source
                else:
                    fn = _embedded_echo_payload
                arguments = (
                    {"size": len(payload)}
                    if qname == "source"
                    else {"payload": payload}
                )
                return engine_process.process_backend.submit(fn, arguments).result(180)

            payload_metrics["environment"][case_name] = _benchmark_payload_case(
                env_submit,
                size=size,
                count=count,
                exchange=exchange,
                warmup=payload_warmup,
            )
            payload_metrics["resident_direct"][case_name] = _benchmark_payload_case(
                resident_submit,
                size=size,
                count=count,
                exchange=exchange,
                warmup=payload_warmup,
            )
            payload_metrics["process_backend"][case_name] = _benchmark_payload_case(
                process_submit,
                size=size,
                count=count,
                exchange=exchange,
                warmup=payload_warmup,
            )
            for backend_name in ("environment", "resident_direct", "process_backend"):
                case = payload_metrics[backend_name][case_name]
                if exchange in ("echo", "recv"):
                    checks[f"payload_{backend_name}_{case_name}_digest"] = bool(
                        case["digest_matches"]
                    )
                checks[f"payload_{backend_name}_{case_name}_count"] = case["n"] == count
        metrics["warm_echo"] = warm
        metrics["payload"] = payload_metrics
        return {"metrics": metrics, "checks": checks}
    finally:
        engine_env.shutdown(wait=True)
        backend_resident.shutdown(wait=True)
        engine_thread.shutdown(wait=True)
        engine_process.shutdown(wait=True)


def _section_concurrency(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    env_root = Path(args.env_root).resolve()
    interpreter = _interpreter(env_root, 0)
    env_name = "env-00"
    if args.quick:
        worker_counts = [1]
        clients = 2
        tasks = 4
        sleep_seconds = 0.005
    else:
        worker_counts = [1, 2, 4, 8]
        clients = 8
        tasks = 40
        sleep_seconds = 0.01
    metrics: dict[str, Any] = {
        "workload": {
            "clients": clients,
            "tasks": tasks,
            "sleep_seconds": sleep_seconds,
        }
    }
    checks: dict[str, bool] = {}

    # Embedded direct-call baseline (client threads call the function directly).
    direct_summary = _run_parallel(
        lambda: _embedded_sleep(sleep_seconds),
        tasks=tasks,
        clients=clients,
        verify=lambda value: _env_verify(value, "done"),
    )
    direct_summary.update({"clients": clients, "tasks": tasks})
    metrics["embedded_direct_sleep"] = direct_summary
    checks["concurrency_embedded_direct"] = direct_summary["n"] == tasks

    # Thread backend baseline.
    engine_thread = ExecutionEngine(max_threads=clients)
    try:
        engine_thread.thread_backend.submit(_embedded_sleep, {"seconds": 0.0}).result(
            30
        )
        thread_summary = _run_parallel(
            lambda: engine_thread.thread_backend.submit(
                _embedded_sleep, {"seconds": sleep_seconds}
            ).result(180),
            tasks=tasks,
            clients=clients,
            verify=lambda value: _env_verify(value, "done"),
        )
        thread_summary.update({"clients": clients, "tasks": tasks})
        metrics["thread_backend"] = thread_summary
        checks["concurrency_thread_backend"] = thread_summary["n"] == tasks
    finally:
        engine_thread.shutdown(wait=True)

    # Process backend baseline (warm the pool to clients processes first).
    engine_process = ExecutionEngine(max_processes=clients)
    try:
        _run_parallel(
            lambda: engine_process.process_backend.submit(
                _embedded_sleep, {"seconds": 0.01}
            ).result(180),
            tasks=clients,
            clients=clients,
            verify=lambda value: _env_verify(value, "done"),
        )
        process_summary = _run_parallel(
            lambda: engine_process.process_backend.submit(
                _embedded_sleep, {"seconds": sleep_seconds}
            ).result(180),
            tasks=tasks,
            clients=clients,
            verify=lambda value: _env_verify(value, "done"),
        )
        process_summary.update({"clients": clients, "tasks": tasks})
        metrics["process_backend"] = process_summary
        checks["concurrency_process_backend"] = process_summary["n"] == tasks
    finally:
        engine_process.shutdown(wait=True)

    # Resident direct-IPC baseline with clients workers.
    backend_resident = _make_resident_backend(clients)
    try:
        for _ in range(clients):
            backend_resident._submit_registered("echo", {"value": 1}).result(60)
        _run_parallel(
            lambda: backend_resident._submit_registered("echo", {"value": 2}).result(
                120
            ),
            tasks=clients * 2,
            clients=clients,
            verify=lambda value: _env_verify(value, 2),
        )
        resident_summary = _run_parallel(
            lambda: backend_resident._submit_registered(
                "sleep", {"seconds": sleep_seconds}
            ).result(180),
            tasks=tasks,
            clients=clients,
            verify=lambda value: _env_verify(value, "done"),
        )
        resident_summary.update(
            {"clients": clients, "tasks": tasks, "workers": clients}
        )
        metrics["resident_direct"] = resident_summary
        checks["concurrency_resident_direct"] = resident_summary["n"] == tasks
    finally:
        backend_resident.shutdown(wait=True)

    # Environment workers: fixed clients, sweep pool size (global capacity >= max).
    engine_env = ExecutionEngine(max_environment_workers=max(worker_counts))
    try:
        for workers in worker_counts:
            env_id = f"scale-env-{workers}"
            generation = f"scale-gen-{workers}"
            target = _target(interpreter, env_id, generation, "sleep_seconds")
            engine_env._register_environment_group(target, max_workers=workers)
            group = engine_env._environment_groups[(env_id, generation)]

            def monitor(peak: dict[str, Any]) -> None:
                peak["peak_budget_used"] = max(
                    peak.get("peak_budget_used", 0),
                    engine_env.environment_budget.used_workers,
                )
                peak["peak_env_workers"] = max(
                    peak.get("peak_env_workers", 0), _count_env_worker_processes()
                )

            try:
                warm_ok = True
                for _ in range(workers):
                    value = engine_env._submit_environment(
                        target, {"seconds": 0.0}
                    ).result(30)
                    warm_ok = warm_ok and value == env_name
                workers_ok = warm_ok and group.worker_count == workers
                summary = _run_parallel(
                    lambda target=target: engine_env._submit_environment(
                        target, {"seconds": sleep_seconds}
                    ).result(180),
                    tasks=tasks,
                    clients=clients,
                    verify=lambda value: _env_verify(value, env_name),
                    monitor=monitor,
                )
                monitor_peak = summary.get("monitor", {})
                summary.update(
                    {
                        "clients": clients,
                        "tasks": tasks,
                        "workers": workers,
                        "sleep_seconds": sleep_seconds,
                        "group_worker_count": group.worker_count,
                    }
                )
                metrics[f"environment_workers_{workers}"] = summary
                checks[f"concurrency_environment_w{workers}"] = (
                    summary["n"] == tasks
                    and workers_ok
                    and group.worker_count == workers
                    and monitor_peak.get("peak_budget_used", 0) <= max(worker_counts)
                )
            finally:
                engine_env._remove_environment_group(env_id, generation, wait=True)
    finally:
        engine_env.shutdown(wait=True)

    return {"metrics": metrics, "checks": checks}


def _register_env(
    engine: Any,
    env_root: Path,
    index: int,
    *,
    qualname: str,
    prefix: str,
    max_workers: int = 1,
    idle_lease: float | None = None,
) -> Any:
    environment_id = f"env-{index:02d}"
    generation_id = f"{prefix}-{index}"
    interpreter = _interpreter(env_root, index)
    target = _target(interpreter, environment_id, generation_id, qualname)
    engine._register_environment_group(
        target,
        max_workers=max_workers,
        idle_lease=idle_lease,
    )
    return target


def _section_many_envs(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    env_root = Path(args.env_root).resolve()
    env_count = args.env_count
    capacity = max(1, min(args.capacity, env_count))
    idle_lease = args.idle_lease
    sleep_seconds = 0.005 if args.quick else 0.02
    metrics: dict[str, Any] = {
        "configuration": {
            "env_count": env_count,
            "capacity": capacity,
            "idle_lease_s": idle_lease,
        }
    }
    checks: dict[str, bool] = {}

    # A. Lazy registration: installed environments cost no worker processes.
    engine_lazy = ExecutionEngine(
        max_environment_workers=capacity,
        max_environment_workers_per_environment=1,
    )
    try:
        before = _process_tree_memory()
        started = time.perf_counter()
        targets = [
            _register_env(
                engine_lazy,
                env_root,
                index,
                qualname="env_id",
                prefix="lazy",
            )
            for index in range(env_count)
        ]
        registration_ms = (time.perf_counter() - started) * 1000.0
        after = _process_tree_memory()
        groups = [
            engine_lazy._environment_groups[
                (target.environment_id, target.generation_id)
            ]
            for target in targets
        ]
        lazy_metrics = _memory_metrics(before, after)
        lazy_metrics.update(
            {
                "registration_ms": round(registration_ms, 3),
                "budget_used": engine_lazy.environment_budget.used_workers,
                "sum_group_workers": sum(group.worker_count for group in groups),
            }
        )
        metrics["lazy_registration"] = lazy_metrics
        checks["lazy_registration_no_workers"] = (
            engine_lazy.environment_budget.used_workers == 0
            and sum(group.worker_count for group in groups) == 0
            and after["child_count"] == 0
        )

        # B. Sequential touch of every environment under bounded capacity.
        samples: list[float] = []
        peak_budget = 0
        peak_children = 0
        all_correct = True
        for index, target in enumerate(targets):
            t0 = time.perf_counter_ns()
            value = engine_lazy._submit_environment(target, {}).result(120)
            samples.append((time.perf_counter_ns() - t0) / 1e6)
            all_correct = all_correct and value == f"env-{index:02d}"
            peak_budget = max(peak_budget, engine_lazy.environment_budget.used_workers)
            peak_children = max(peak_children, _count_descendant_children())
        time.sleep(0.3)
        final_budget = engine_lazy.environment_budget.used_workers
        final_children = _count_descendant_children()
        touched = _process_tree_memory()
        sequential_metrics = _summarize_samples(samples)
        sequential_metrics.update(
            {
                "env_count": env_count,
                "capacity": capacity,
                "total_ms": round(sum(samples), 3),
                "peak_budget_used": peak_budget,
                "peak_child_count": peak_children,
                "final_budget_used": final_budget,
                "final_child_count": final_children,
                "after_process_tree": {
                    "host_rss_mib": touched["host_rss_mib"],
                    "host_pss_mib": touched["host_pss_mib"],
                    "worker_count": touched["worker_count"],
                    "workers_rss_mib": touched["workers_rss_mib"],
                    "workers_pss_mib": touched["workers_pss_mib"],
                    "total_rss_mib": touched["total_rss_mib"],
                    "total_pss_mib": touched["total_pss_mib"],
                },
            }
        )
        metrics["sequential_touch"] = sequential_metrics
        checks["sequential_touch_bounded_and_correct"] = (
            all_correct and peak_budget <= capacity and final_budget <= capacity
        )
    finally:
        engine_lazy.shutdown(wait=True)

    # C. Idle eviction of warm workers and lazy restart.
    engine_idle = ExecutionEngine(
        max_environment_workers=capacity,
        max_environment_workers_per_environment=1,
        environment_idle_lease=idle_lease,
    )
    try:
        idle_targets = [
            _register_env(
                engine_idle,
                env_root,
                index,
                qualname="env_id",
                prefix="idle",
                idle_lease=idle_lease,
            )
            for index in range(capacity)
        ]
        before_evict = _process_tree_memory()

        def call_idle(index: int) -> str:
            return engine_idle._submit_environment(idle_targets[index], {}).result(120)

        with concurrent.futures.ThreadPoolExecutor(max_workers=capacity) as pool:
            values = list(pool.map(call_idle, range(capacity)))
        idle_ok = all(value == f"env-{index:02d}" for index, value in enumerate(values))
        initial_used = engine_idle.environment_budget.used_workers
        time.sleep(0.02)
        warm_snapshot = _process_tree_memory()
        evict_started = time.perf_counter()
        deadline = time.monotonic() + max(5.0, idle_lease * 20 + 2.0)
        evicted = False
        while time.monotonic() < deadline:
            if (
                engine_idle.environment_budget.used_workers == 0
                and _count_descendant_children() == 0
            ):
                evicted = True
                break
            time.sleep(0.01)
        eviction_wait_ms = (time.perf_counter() - evict_started) * 1000.0
        after_evict = _process_tree_memory()
        post_ok = False
        post_call_ms = 0.0
        post_used = 0
        post_children = 0
        if evicted:
            t0 = time.perf_counter_ns()
            value = engine_idle._submit_environment(idle_targets[0], {}).result(120)
            post_call_ms = (time.perf_counter_ns() - t0) / 1e6
            post_ok = value == "env-00"
            post_used = engine_idle.environment_budget.used_workers
            post_children = _count_descendant_children()
        idle_metrics = {
            "idle_lease_s": idle_lease,
            "initial_budget_used": initial_used,
            "warm_worker_count": warm_snapshot["worker_count"],
            "warm_workers_rss_mib": warm_snapshot["workers_rss_mib"],
            "warm_total_rss_mib": warm_snapshot["total_rss_mib"],
            "evicted": evicted,
            "eviction_wait_ms": round(eviction_wait_ms, 3),
            "after_evict_worker_count": after_evict["worker_count"],
            "after_evict_host_rss_mib": after_evict["host_rss_mib"],
            "after_evict_total_rss_mib": after_evict["total_rss_mib"],
            "post_eviction_call_ms": round(post_call_ms, 3),
            "post_eviction_budget_used": post_used,
            "post_eviction_child_count": post_children,
            "before_evict_host_rss_mib": before_evict["host_rss_mib"],
        }
        metrics["idle_eviction"] = idle_metrics
        checks["idle_eviction_and_lazy_restart"] = (
            idle_ok
            and initial_used == capacity
            and evicted
            and post_ok
            and post_used >= 1
        )
    finally:
        engine_idle.shutdown(wait=True)

    # D. Concurrent burst across all environments: bounded vs full capacity.
    capacities = [capacity] if capacity >= env_count else [capacity, env_count]
    for cap in capacities:
        engine_burst = ExecutionEngine(
            max_environment_workers=cap,
            max_environment_workers_per_environment=1,
        )
        try:
            burst_targets = [
                _register_env(
                    engine_burst,
                    env_root,
                    index,
                    qualname="sleep_seconds",
                    prefix=f"burst-{cap}",
                )
                for index in range(env_count)
            ]
            before = _process_tree_memory()

            def monitor(peak: dict[str, Any]) -> None:
                peak["peak_budget_used"] = max(
                    peak.get("peak_budget_used", 0),
                    engine_burst.environment_budget.used_workers,
                )
                peak["peak_env_workers"] = max(
                    peak.get("peak_env_workers", 0), _count_env_worker_processes()
                )
                peak["peak_child_count"] = max(
                    peak.get("peak_child_count", 0),
                    _count_descendant_children(),
                )

            counter = {"next": 0}
            result_lock = threading.Lock()
            seen_results: list[str] = []

            def next_submit() -> Any:
                with result_lock:
                    index = counter["next"]
                    counter["next"] += 1
                target = burst_targets[index]
                return engine_burst._submit_environment(
                    target,
                    {"seconds": sleep_seconds},
                    queue_timeout=30.0,
                ).result(120)

            def verify_env_result(value: Any) -> None:
                _require(
                    isinstance(value, str) and value.startswith("env-"),
                    f"unexpected burst result {value!r}",
                )
                with result_lock:
                    seen_results.append(value)

            summary = _run_parallel(
                next_submit,
                tasks=env_count,
                clients=env_count,
                verify=verify_env_result,
                monitor=monitor,
            )
            expected_names = {f"env-{index:02d}" for index in range(env_count)}
            time.sleep(0.3)
            after = _process_tree_memory()
            burst_meta = _memory_metrics(before, after)
            burst_meta.update(
                {
                    "env_count": env_count,
                    "capacity": cap,
                    "sleep_seconds": sleep_seconds,
                    "summary": summary,
                    "peak_budget_used": summary.get("monitor", {}).get(
                        "peak_budget_used", 0
                    ),
                    "peak_env_workers": summary.get("monitor", {}).get(
                        "peak_env_workers", 0
                    ),
                    "peak_child_count": summary.get("monitor", {}).get(
                        "peak_child_count", 0
                    ),
                    "final_budget_used": engine_burst.environment_budget.used_workers,
                }
            )
            metrics[f"concurrent_capacity_{cap}"] = burst_meta
            checks[f"concurrent_capacity_{cap}"] = (
                summary["n"] == env_count
                and set(seen_results) == expected_names
                and burst_meta["peak_budget_used"] <= cap
                and burst_meta["final_budget_used"] <= cap
            )
        finally:
            engine_burst.shutdown(wait=True)

    # E. Many-resident-workers baseline (same count as installed environments).
    backend_resident = _make_resident_backend(env_count)
    try:
        resident_before = _process_tree_memory()
        started = time.perf_counter()
        for index in range(env_count):
            value = backend_resident._submit_registered(
                "echo", {"value": index}
            ).result(120)
            _require(value == index, "resident echo mismatch")
        resident_start_ms = (time.perf_counter() - started) * 1000.0
        time.sleep(0.1)
        resident_after = _process_tree_memory()
        resident_workers = len(backend_resident._direct._workers)
        _run_parallel(
            lambda: backend_resident._submit_registered("echo", {"value": 2}).result(
                120
            ),
            tasks=env_count * 2,
            clients=env_count,
            verify=lambda value: _env_verify(value, 2),
        )
        resident_summary = _run_parallel(
            lambda: backend_resident._submit_registered(
                "sleep", {"seconds": sleep_seconds}
            ).result(180),
            tasks=env_count,
            clients=env_count,
            verify=lambda value: _env_verify(value, "done"),
        )
        resident_memory = _memory_metrics(resident_before, resident_after)
        resident_memory.update(
            {
                "env_count": env_count,
                "workers": resident_workers,
                "startup_ms": round(resident_start_ms, 3),
                "sleep_seconds": sleep_seconds,
                "summary": resident_summary,
            }
        )
        metrics["resident_many"] = resident_memory
        checks["resident_many"] = (
            resident_workers == env_count and resident_summary["n"] == env_count
        )
    finally:
        backend_resident.shutdown(wait=True)

    return {"metrics": metrics, "checks": checks}


def _section_memory_embedded(args: argparse.Namespace) -> dict[str, Any]:
    snapshot = _process_tree_memory()
    metrics = _memory_metrics(snapshot, snapshot)
    metrics.update({"note": "host baseline after toolregistry import; no backend"})
    return {
        "metrics": {"memory": metrics},
        "checks": {"memory_embedded_no_children": snapshot["child_count"] == 0},
    }


def _section_memory_thread(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    workers = args.backend_workers
    engine = ExecutionEngine(max_threads=workers)
    before = _process_tree_memory()
    try:
        summary = _run_parallel(
            lambda: engine.thread_backend.submit(
                _embedded_sleep, {"seconds": 0.05}
            ).result(60),
            tasks=workers,
            clients=workers,
            verify=lambda value: _env_verify(value, "done"),
        )
        time.sleep(0.05)
        after = _process_tree_memory()
        metrics = _memory_metrics(before, after)
        metrics.update({"workers": workers, "summary": summary})
        return {
            "metrics": {"memory": metrics},
            "checks": {
                "memory_thread": summary["n"] == workers and after["child_count"] == 0
            },
        }
    finally:
        engine.shutdown(wait=True)


def _section_memory_process(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    workers = args.backend_workers
    engine = ExecutionEngine(max_processes=workers)
    before = _process_tree_memory()
    try:
        summary = _run_parallel(
            lambda: engine.process_backend.submit(
                _embedded_sleep, {"seconds": 0.1}
            ).result(120),
            tasks=workers,
            clients=workers,
            verify=lambda value: _env_verify(value, "done"),
        )
        time.sleep(0.1)
        after = _process_tree_memory()
        metrics = _memory_metrics(before, after)
        metrics.update({"workers": workers, "summary": summary})
        return {
            "metrics": {"memory": metrics},
            "checks": {
                "memory_process": summary["n"] == workers and after["worker_count"] >= 1
            },
        }
    finally:
        engine.shutdown(wait=True)


def _section_memory_resident(args: argparse.Namespace) -> dict[str, Any]:
    workers = args.env_count
    backend = _make_resident_backend(workers)
    before = _process_tree_memory()
    ok = True
    try:
        started = time.perf_counter()
        for index in range(workers):
            value = backend._submit_registered("echo", {"value": index}).result(120)
            ok = ok and value == index
        startup_ms = (time.perf_counter() - started) * 1000.0
        time.sleep(0.1)
        after = _process_tree_memory()
        metrics = _memory_metrics(before, after)
        metrics.update({"workers": workers, "startup_ms": round(startup_ms, 3)})
        return {
            "metrics": {"memory": metrics},
            "checks": {"memory_resident": ok and after["worker_count"] >= workers},
        }
    finally:
        backend.shutdown(wait=True)


def _section_memory_env_capacity(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    env_root = Path(args.env_root).resolve()
    workers = max(1, min(args.capacity, args.env_count))
    engine = ExecutionEngine(
        max_environment_workers=workers,
        max_environment_workers_per_environment=1,
    )
    before = _process_tree_memory()
    ok = True
    try:
        started = time.perf_counter()
        targets = []
        for index in range(workers):
            target = _register_env(
                engine,
                env_root,
                index,
                qualname="env_id",
                prefix="mem-cap",
            )
            targets.append(target)
        for index, target in enumerate(targets):
            value = engine._submit_environment(target, {}).result(120)
            ok = ok and value == f"env-{index:02d}"
        startup_ms = (time.perf_counter() - started) * 1000.0
        time.sleep(0.1)
        after = _process_tree_memory()
        metrics = _memory_metrics(before, after)
        metrics.update(
            {
                "workers": workers,
                "capacity": args.capacity,
                "env_count": args.env_count,
                "startup_ms": round(startup_ms, 3),
                "budget_used": engine.environment_budget.used_workers,
            }
        )
        return {
            "metrics": {"memory": metrics},
            "checks": {
                "memory_env_capacity": ok
                and engine.environment_budget.used_workers == workers
                and after["worker_count"] >= workers
            },
        }
    finally:
        engine.shutdown(wait=True)


def _section_memory_env_all(args: argparse.Namespace) -> dict[str, Any]:
    from toolregistry.api import ExecutionEngine

    env_root = Path(args.env_root).resolve()
    workers = args.env_count
    engine = ExecutionEngine(
        max_environment_workers=workers,
        max_environment_workers_per_environment=1,
    )
    before = _process_tree_memory()
    ok = True
    try:
        started = time.perf_counter()
        targets = []
        for index in range(workers):
            target = _register_env(
                engine,
                env_root,
                index,
                qualname="env_id",
                prefix="mem-all",
            )
            targets.append(target)
        for index, target in enumerate(targets):
            value = engine._submit_environment(target, {}).result(120)
            ok = ok and value == f"env-{index:02d}"
        startup_ms = (time.perf_counter() - started) * 1000.0
        time.sleep(0.1)
        after = _process_tree_memory()
        metrics = _memory_metrics(before, after)
        metrics.update(
            {
                "workers": workers,
                "env_count": workers,
                "startup_ms": round(startup_ms, 3),
                "budget_used": engine.environment_budget.used_workers,
            }
        )
        return {
            "metrics": {"memory": metrics},
            "checks": {
                "memory_env_all": ok
                and engine.environment_budget.used_workers == workers
                and after["worker_count"] == workers
            },
        }
    finally:
        engine.shutdown(wait=True)


_SECTIONS: dict[str, Any] = {
    "cold": _section_cold,
    "warm_payload": _section_warm_payload,
    "concurrency": _section_concurrency,
    "many_envs": _section_many_envs,
    "memory_embedded": _section_memory_embedded,
    "memory_thread": _section_memory_thread,
    "memory_process": _section_memory_process,
    "memory_resident": _section_memory_resident,
    "memory_env_capacity": _section_memory_env_capacity,
    "memory_env_all": _section_memory_env_all,
}


# ---------------------------------------------------------------------------
# Worker entry point
# ---------------------------------------------------------------------------


def _run_worker(args: argparse.Namespace) -> int:
    import toolregistry

    expected = (Path(args.src).resolve() / "src" / "toolregistry").resolve()
    actual = Path(toolregistry.__file__).resolve()
    if expected not in actual.parents:
        print(
            f"worker imported {actual}, expected under {expected}",
            file=sys.stderr,
        )
        return 2
    if args.cpu is not None and args.section in ("cold", "warm_payload"):
        if hasattr(os, "sched_setaffinity"):
            try:
                os.sched_setaffinity(0, {args.cpu})
            except OSError as exc:
                print(f"warning: cannot pin CPU {args.cpu}: {exc}", file=sys.stderr)
    section_func = _SECTIONS[args.section]
    result = section_func(args)
    payload = {
        "section": args.section,
        "round": args.round,
        "python": sys.version.split()[0],
        "module": str(actual),
        "host": os.uname().nodename,
        "cpu": args.cpu,
        "loadavg_at_end": list(os.getloadavg()),
        "metrics": result["metrics"],
        "checks": result["checks"],
    }
    print(json.dumps(payload, sort_keys=True))
    return 0


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def _create_target_environments(env_root: Path, count: int) -> dict[str, Any]:
    env_root.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    interpreters: list[str] = []
    for index in range(count):
        env_name = f"env-{index:02d}"
        venv_dir = env_root / env_name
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
        package = Path(purelib) / "bench_env_target"
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        source = _TARGET_SOURCE.replace("__ENV_NAME__", env_name)
        (package / "tools.py").write_text(source, encoding="utf-8")
        interpreters.append(python)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "setup_ms": round(elapsed_ms, 3),
        "per_env_ms": round(elapsed_ms / max(count, 1), 3),
        "interpreters": interpreters,
    }


def _aggregate_value(values: list[Any]) -> Any:
    if not values:
        return None
    if all(isinstance(value, dict) for value in values):
        keys: list[str] = []
        for value in values:
            for key in value:
                if key not in keys:
                    keys.append(key)
        return {
            key: _aggregate_value([value[key] for value in values if key in value])
            for key in keys
        }
    if all(isinstance(value, list) for value in values):
        lengths = [len(value) for value in values]
        return {"round_lengths": lengths, "n": sum(lengths)}
    if all(isinstance(value, bool) for value in values):
        return values[0] if all(value == values[0] for value in values) else values
    if all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in values
    ):
        numeric = [float(value) for value in values]
        return {
            "median": round(statistics.median(numeric), 6),
            "min": round(min(numeric), 6),
            "max": round(max(numeric), 6),
            "values": values,
        }
    if all(value is None for value in values):
        return None
    if all(isinstance(value, str) for value in values):
        unique = list(dict.fromkeys(values))
        return unique[0] if len(unique) == 1 else unique
    return values


def _aggregate_rounds(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    sections: dict[str, Any] = {}
    for section in SECTION_ORDER:
        section_rounds = [
            item["sections"][section] for item in rounds if section in item["sections"]
        ]
        if not section_rounds:
            continue
        check_names: list[str] = []
        for item in section_rounds:
            for name in item["checks"]:
                if name not in check_names:
                    check_names.append(name)
        checks = {
            name: all(bool(item["checks"].get(name, False)) for item in section_rounds)
            for name in check_names
        }
        sections[section] = {
            "metrics": _aggregate_value([item["metrics"] for item in section_rounds]),
            "checks": checks,
        }
    return {"sections": sections}


def _all_checks_passed(aggregate: dict[str, Any]) -> bool:
    for section in aggregate["sections"].values():
        for ok in section["checks"].values():
            if not ok:
                return False
    return True


def _worker_command(
    script: Path,
    section: str,
    args: argparse.Namespace,
    env_root: Path,
    round_index: int,
) -> list[str]:
    command = [
        sys.executable,
        str(script),
        "--worker",
        "--section",
        section,
        "--src",
        str(args.src),
        "--env-root",
        str(env_root),
        "--round",
        str(round_index),
        "--env-count",
        str(args.env_count),
        "--capacity",
        str(args.capacity),
        "--idle-lease",
        str(args.idle_lease),
        "--n-warm",
        str(args.n_warm),
        "--n-cold",
        str(args.n_cold),
        "--backend-workers",
        str(args.backend_workers),
    ]
    if args.quick:
        command.append("--quick")
    if args.cpu is not None:
        command.extend(["--cpu", str(args.cpu)])
    return command


def _collect(args: argparse.Namespace) -> int:
    src = Path(args.src).resolve()
    if not (src / "src" / "toolregistry").is_dir():
        print(f"{src} is not a toolregistry source tree", file=sys.stderr)
        return 2
    args.src = str(src)
    script = Path(__file__).resolve()
    if args.workdir:
        workdir = Path(args.workdir).resolve()
        workdir.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        workdir = Path(tempfile.mkdtemp(prefix="tr-env-bench-"))
        cleanup = not args.keep_workdir
    log_dir: Path | None = None
    if args.log_dir:
        log_dir = Path(args.log_dir).resolve()
        log_dir.mkdir(parents=True, exist_ok=True)
    base_env = os.environ.copy()
    source_path = str(src / "src")
    existing = base_env.get("PYTHONPATH")
    base_env["PYTHONPATH"] = (
        f"{source_path}{os.pathsep}{existing}" if existing else source_path
    )
    base_env["PYTHONHASHSEED"] = "0"
    rounds: list[dict[str, Any]] = []
    try:
        for round_index in range(args.rounds):
            round_dir = workdir / f"round-{round_index}"
            env_root = round_dir / "envs"
            print(
                f"round {round_index + 1}/{args.rounds}: creating "
                f"{args.env_count} target environments in {env_root}",
                file=sys.stderr,
                flush=True,
            )
            env_setup = _create_target_environments(env_root, args.env_count)
            sections: dict[str, Any] = {}
            for section in SECTION_ORDER:
                print(
                    f"round {round_index + 1}/{args.rounds}: section {section}",
                    file=sys.stderr,
                    flush=True,
                )
                command = _worker_command(script, section, args, env_root, round_index)
                proc = subprocess.run(
                    command,
                    env=base_env,
                    text=True,
                    capture_output=True,
                )
                if log_dir is not None:
                    (log_dir / f"r{round_index}-{section}.stderr.log").write_text(
                        proc.stderr, encoding="utf-8"
                    )
                    (log_dir / f"r{round_index}-{section}.stdout.log").write_text(
                        proc.stdout, encoding="utf-8"
                    )
                if proc.returncode != 0:
                    sys.stderr.write(
                        f"section {section} failed rc={proc.returncode}\n"
                        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}\n"
                    )
                    return proc.returncode
                lines = [line for line in proc.stdout.splitlines() if line.strip()]
                if not lines:
                    sys.stderr.write(
                        f"section {section} produced no output\n{proc.stderr}\n"
                    )
                    return 1
                try:
                    payload = json.loads(lines[-1])
                except json.JSONDecodeError as exc:
                    sys.stderr.write(
                        f"section {section} produced non-JSON output: "
                        f"{exc}\n{proc.stdout}\n"
                    )
                    return 1
                sections[section] = {
                    "metrics": payload["metrics"],
                    "checks": payload["checks"],
                    "meta": {
                        "python": payload.get("python"),
                        "module": payload.get("module"),
                        "host": payload.get("host"),
                        "cpu": payload.get("cpu"),
                        "loadavg_at_end": payload.get("loadavg_at_end"),
                    },
                }
            rounds.append(
                {
                    "round": round_index,
                    "env_setup": env_setup,
                    "sections": sections,
                }
            )
    finally:
        if cleanup:
            shutil.rmtree(workdir, ignore_errors=True)
    aggregate = _aggregate_rounds(rounds)
    checks_all_passed = _all_checks_passed(aggregate)
    result = {
        "args": {
            "src": str(src),
            "rounds": args.rounds,
            "env_count": args.env_count,
            "capacity": args.capacity,
            "idle_lease": args.idle_lease,
            "n_warm": args.n_warm,
            "n_cold": args.n_cold,
            "backend_workers": args.backend_workers,
            "quick": args.quick,
            "cpu": args.cpu,
            "workdir": str(workdir),
        },
        "host": {
            "nodename": os.uname().nodename,
            "machine": os.uname().machine,
            "cpu_count": os.cpu_count(),
            "python": sys.version.split()[0],
            "loadavg_at_end": list(os.getloadavg()),
        },
        "aggregate": aggregate,
        "checks_all_passed": checks_all_passed,
        "rounds": rounds,
    }
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.output:
        output = Path(args.output)
        if output.parent and not output.parent.exists():
            output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if checks_all_passed else 1


def _apply_quick_defaults(args: argparse.Namespace) -> None:
    if not args.quick:
        return
    args.rounds = 1
    args.env_count = 2
    args.capacity = 1
    args.idle_lease = 0.15
    args.n_warm = 5
    args.n_cold = 1
    args.backend_workers = 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "command",
        nargs="?",
        choices=["collect"],
        default="collect",
        help="collection command (default: collect)",
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--section", choices=list(SECTION_ORDER))
    parser.add_argument("--src", help="ToolRegistry source tree root")
    parser.add_argument("--env-root", help=argparse.SUPPRESS)
    parser.add_argument("--round", type=int, default=0)
    parser.add_argument("--output", help="Write JSON report to this path")
    parser.add_argument("--workdir", help="Use this directory for venvs/logs")
    parser.add_argument("--keep-workdir", action="store_true")
    parser.add_argument("--log-dir", help="Write per-section worker logs here")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--env-count", type=int, default=16)
    parser.add_argument("--capacity", type=int, default=4)
    parser.add_argument("--idle-lease", type=float, default=0.5)
    parser.add_argument("--n-warm", type=int, default=1000)
    parser.add_argument("--n-cold", type=int, default=15)
    parser.add_argument("--backend-workers", type=int, default=8)
    parser.add_argument("--cpu", type=int, default=None)
    parser.add_argument("--quick", action="store_true")
    args = parser.parse_args(argv)
    _apply_quick_defaults(args)
    if args.worker:
        if not args.section or not args.src or not args.env_root:
            parser.error("--worker requires --section, --src and --env-root")
        return _run_worker(args)
    if not args.src:
        args.src = str(Path(__file__).resolve().parents[2])
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if args.env_count < 1:
        parser.error("--env-count must be positive")
    if args.capacity < 1:
        parser.error("--capacity must be positive")
    if args.idle_lease <= 0:
        parser.error("--idle-lease must be positive")
    if args.n_warm < 1:
        parser.error("--n-warm must be positive")
    if args.n_cold < 1:
        parser.error("--n-cold must be positive")
    if args.backend_workers < 1:
        parser.error("--backend-workers must be positive")
    return _collect(args)


if __name__ == "__main__":
    raise SystemExit(main())

"""Benchmark the resident direct-IPC hot path against a baseline checkout.

The script is both a worker and an orchestrator:

* Worker mode runs one variant from ``PYTHONPATH`` and prints one JSON line
  with per-round latency percentiles, throughput, and correctness checks.
* Orchestrator mode alternates baseline and optimized workers in subprocesses
  (round order flips every round) using this same script for both variants.

Only the standard library is required; the package under test is imported
from the source path supplied by the orchestrator.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path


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


def _benchmark_calls(
    backend,
    tool_id: str,
    kwargs: dict,
    n: int,
    *,
    execution_id: str | None = None,
    execution_timeout: float | None = None,
    expected=None,
) -> dict:
    options = {}
    if execution_id is not None:
        options["execution_id"] = execution_id
    if execution_timeout is not None:
        options["execution_timeout"] = execution_timeout
    warm = backend._submit_registered(tool_id, kwargs, **options)
    value = warm.result(30)
    if expected is not None:
        assert value == expected, (value, expected)
    latencies_ns: list[int] = []
    start = time.perf_counter()
    for _ in range(n):
        t0 = time.perf_counter_ns()
        result = backend._submit_registered(tool_id, kwargs, **options).result(30)
        latencies_ns.append(time.perf_counter_ns() - t0)
        if expected is not None and result != expected:
            raise AssertionError((result, expected))
    elapsed = time.perf_counter() - start
    latencies_us = [value / 1000.0 for value in latencies_ns]
    return {
        "n": n,
        "elapsed_s": elapsed,
        "throughput_ops_s": n / elapsed,
        "latency_p50_us": _percentile(latencies_us, 50),
        "latency_p95_us": _percentile(latencies_us, 95),
        "latency_p99_us": _percentile(latencies_us, 99),
        "latency_max_us": max(latencies_us),
    }


def _run_checks() -> dict:
    import os as _os
    import tempfile as _tempfile
    import time as _time

    from concurrent.futures.process import BrokenProcessPool

    from toolregistry.executor._direct_ipc import _QueueFull, _WorkerLost
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    def echo(value=0):
        return value

    def sleep(secs):
        _time.sleep(secs)

    def emit(_ctx, n):
        for index in range(n):
            _ctx.report_result(index)
        return "done"

    def early_emit(_ctx):
        _ctx.report_result("early")
        _time.sleep(0.25)
        return "final"

    def crash(path):
        with open(path, "a") as handle:
            handle.write("once\n")
        _os._exit(7)

    checks: dict[str, bool] = {}
    backend = _DirectResidentWorkerBackend(
        {
            "echo": echo,
            "sleep": sleep,
            "emit": emit,
            "early": early_emit,
            "crash": crash,
        }
    )
    try:
        assert backend._submit_registered("echo", {"value": 7}).result(10) == 7

        handle = backend._submit_registered(
            "echo", {"value": 9}, execution_id="fixed-id"
        )
        assert handle.execution_id == "fixed-id"
        assert handle.result(10) == 9
        generated = backend._submit_registered("echo", {"value": 10})
        first_id = generated.execution_id
        assert first_id and generated.execution_id == first_id
        assert generated.result(10) == 10
        checks["ids"] = True

        events: list[int] = []
        handle = backend._submit_registered("emit", {"n": 200})
        handle.on_progress(events.append)
        assert handle.result(15) == "done"
        assert [event.detail for event in events] == list(range(200))
        checks["progress_order"] = True

        early_events: list[str] = []
        handle = backend._submit_registered("early", {})
        _time.sleep(0.05)
        handle.on_progress(early_events.append)
        assert handle.result(10) == "final"
        assert [event.detail for event in early_events] == ["early"]
        checks["late_progress_replay"] = True

        running = backend._submit_registered("sleep", {"secs": 0.4})
        queued = backend._submit_registered("echo", {"value": 1}, queue_timeout=0.01)
        try:
            queued.result(10)
            raise AssertionError("queue deadline did not fire")
        except TimeoutError as exc:
            assert "queue deadline" in str(exc)
        assert running.result(10) is None
        checks["queue_deadline"] = True

        expired = backend._submit_registered(
            "sleep", {"secs": 10}, execution_timeout=0.1
        )
        try:
            expired.result(10)
            raise AssertionError("execution deadline did not fire")
        except TimeoutError as exc:
            assert "execution deadline" in str(exc)
        assert backend._submit_registered("echo", {"value": 42}).result(15) == 42
        checks["execution_deadline_recovery"] = True

        running = backend._submit_registered("sleep", {"secs": 10})
        deadline = _time.monotonic() + 5
        while not running._future.running() and _time.monotonic() < deadline:
            _time.sleep(0.001)
        assert running._hard_cancel()
        try:
            running.result(10)
            raise AssertionError("hard cancel did not fail the call")
        except _WorkerLost:
            pass
        assert backend._submit_registered("echo", {"value": 43}).result(15) == 43
        checks["hard_cancel_recovery"] = True

        with _tempfile.TemporaryDirectory() as tmp:
            marker = _os.path.join(tmp, "calls")
            crashed = backend._submit_registered("crash", {"path": marker})
            try:
                crashed.result(10)
                raise AssertionError("worker crash did not fail the call")
            except BrokenProcessPool:
                pass
            assert backend._submit_registered("echo", {"value": 44}).result(15) == 44
            with open(marker) as handle_file:
                assert handle_file.read() == "once\n"
        checks["no_replay"] = True
    finally:
        backend.shutdown(wait=True)

    backpressure = _DirectResidentWorkerBackend({"sleep": sleep})
    try:
        handles = [
            backpressure._submit_registered("sleep", {"secs": 10}) for _ in range(256)
        ]
        try:
            backpressure._submit_registered("sleep", {"secs": 10})
            raise AssertionError("admission limit did not fire")
        except _QueueFull:
            pass
        assert handles[-1].cancel()
        checks["bounded_admission"] = True
    finally:
        backpressure.shutdown(wait=False)

    return {"ok": all(checks.values()), "details": checks}


def _run_worker(args: argparse.Namespace) -> None:
    if args.cpu is not None and hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(0, {args.cpu})
        except OSError:
            pass
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    def echo(value=0):
        return value

    backend = _DirectResidentWorkerBackend({"echo": echo})
    try:
        workloads = {
            "echo": _benchmark_calls(
                backend, "echo", {"value": 42}, args.n_echo, expected=42
            ),
            "echo_timed": _benchmark_calls(
                backend,
                "echo",
                {"value": 42},
                args.n_timed,
                execution_timeout=5.0,
                expected=42,
            ),
            "echo_with_id": _benchmark_calls(
                backend,
                "echo",
                {"value": 42},
                args.n_id,
                execution_id="bench-id",
                expected=42,
            ),
        }
    finally:
        backend.shutdown(wait=True)

    checks = {"ok": True, "details": {}}
    if args.checks:
        checks = _run_checks()

    payload = {
        "label": args.label,
        "round": args.round,
        "python": sys.version.split()[0],
        "workloads": workloads,
        "checks": checks,
    }
    print(json.dumps(payload, sort_keys=True))


def _orchestrate(args: argparse.Namespace) -> int:
    script = str(Path(__file__).resolve())
    variants = [
        ("baseline", args.baseline_src),
        ("optimized", args.optimized_src),
    ]
    runs: list[dict] = []
    for round_index in range(args.rounds):
        order = variants if round_index % 2 == 0 else list(reversed(variants))
        for label, src in order:
            env = os.environ.copy()
            existing = env.get("PYTHONPATH")
            env["PYTHONPATH"] = f"{src}{os.pathsep}{existing}" if existing else src
            env["PYTHONHASHSEED"] = "0"
            command = [
                sys.executable,
                script,
                "--worker",
                "--label",
                label,
                "--round",
                str(round_index),
                "--n-echo",
                str(args.n_echo),
                "--n-timed",
                str(args.n_timed),
                "--n-id",
                str(args.n_id),
            ]
            if args.cpu is not None:
                command.extend(["--cpu", str(args.cpu)])
            if round_index == 0:
                command.append("--checks")
            proc = subprocess.run(command, env=env, text=True, capture_output=True)
            if proc.returncode != 0:
                sys.stderr.write(proc.stderr)
                return proc.returncode
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            runs.append(payload)
            checks = payload["checks"]
            if not checks.get("ok"):
                sys.stderr.write(f"checks failed for {label}: {checks}\n")
                return 1
            print(
                f"round={round_index} label={label} "
                f"echo={payload['workloads']['echo']['throughput_ops_s']:.1f}ops/s "
                f"timed={payload['workloads']['echo_timed']['throughput_ops_s']:.1f}ops/s",
                file=sys.stderr,
            )

    summary: dict[str, dict] = {}
    for label, _src in variants:
        label_runs = [run for run in runs if run["label"] == label]
        per_workload: dict[str, dict] = {}
        for workload in label_runs[0]["workloads"]:
            entries = [run["workloads"][workload] for run in label_runs]
            throughputs = [entry["throughput_ops_s"] for entry in entries]
            per_workload[workload] = {
                "rounds": len(entries),
                "throughput_p50_ops_s": statistics.median(throughputs),
                "throughput_p95_ops_s": _percentile(throughputs, 95),
                "throughput_min_ops_s": min(throughputs),
                "throughput_max_ops_s": max(throughputs),
                "latency_p50_us": statistics.median(
                    entry["latency_p50_us"] for entry in entries
                ),
                "latency_p95_us": statistics.median(
                    entry["latency_p95_us"] for entry in entries
                ),
            }
        summary[label] = per_workload

    ratios: dict[str, dict] = {}
    for workload in summary["baseline"]:
        base = summary["baseline"][workload]
        opt = summary["optimized"][workload]
        ratios[workload] = {
            "throughput_p50_ratio": (
                opt["throughput_p50_ops_s"] / base["throughput_p50_ops_s"]
            ),
            "latency_p50_ratio": opt["latency_p50_us"] / base["latency_p50_us"],
            "latency_p95_ratio": opt["latency_p95_us"] / base["latency_p95_us"],
        }
    result = {
        "args": {
            "rounds": args.rounds,
            "n_echo": args.n_echo,
            "n_timed": args.n_timed,
            "n_id": args.n_id,
            "cpu": args.cpu,
        },
        "summary": summary,
        "ratios_optimized_over_baseline": ratios,
        "runs": runs,
    }
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--label", default="worker")
    parser.add_argument("--round", type=int, default=0)
    parser.add_argument("--checks", action="store_true")
    parser.add_argument("--baseline-src")
    parser.add_argument("--optimized-src")
    parser.add_argument("--rounds", type=int, default=8)
    parser.add_argument("--n-echo", type=int, default=3000)
    parser.add_argument("--n-timed", type=int, default=1500)
    parser.add_argument("--n-id", type=int, default=1500)
    parser.add_argument("--cpu", type=int, default=None)
    parser.add_argument("--out")
    args = parser.parse_args()
    if args.worker:
        _run_worker(args)
        return 0
    if not args.baseline_src or not args.optimized_src:
        parser.error("--baseline-src and --optimized-src are required")
    return _orchestrate(args)


if __name__ == "__main__":
    raise SystemExit(main())

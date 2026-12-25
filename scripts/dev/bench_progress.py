"""Alternating A/B benchmark for ExecutionContext allocation and observers.

The orchestrator runs the same worker script in fresh subprocesses against a
baseline source tree and a candidate source tree.  Each round alternates the
order of the two trees on the same host so drift affects both sides.  Workers
measure P50/P95 per-operation latency, aggregate throughput, and correctness
of cancellation, bounded history, ordering, and observer isolation.

Run on the benchmark host (lambda10) from either tree::

    python scripts/dev/bench_progress.py \
        --baseline-src /path/to/base --candidate-src /path/to/cand --rounds 5
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

MICRO_SAMPLES = 151
RESIDENT_SAMPLES = 300


def _echo(x: Any) -> Any:
    return x


def _emit(n: int, _ctx) -> int:  # type: ignore[no-untyped-def]
    for i in range(n):
        _ctx.report_result(i)
    return n


def _percentile(values: list[float], quantile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(quantile * len(ordered)) - 1))
    return ordered[index]


def _format_latency(ns: float) -> str:
    if ns >= 1_000_000:
        return f"{ns / 1_000_000:.2f} ms"
    if ns >= 1_000:
        return f"{ns / 1_000:.2f} us"
    return f"{ns:.1f} ns"


def _measure_batch(
    batch_fn: Any,
    batch: int,
    samples: int = MICRO_SAMPLES,
    warmup: int = 3,
) -> tuple[list[float], int, int]:
    for _ in range(warmup):
        batch_fn(batch)
    latencies: list[float] = []
    elapsed_ns = 0
    for _ in range(samples):
        start = time.perf_counter_ns()
        batch_fn(batch)
        duration = time.perf_counter_ns() - start
        latencies.append(duration / batch)
        elapsed_ns += duration
    return latencies, batch * samples, elapsed_ns


def _worker_correctness() -> dict[str, bool]:
    import threading

    from toolregistry.executor import (
        CancelledError,
        ExecutionContext,
        InlineBackend,
        ProgressReport,
    )

    checks: dict[str, bool] = {}

    ctx = ExecutionContext()
    for i in range(100):
        ctx.report_result(i)
    late: list[ProgressReport] = []
    ctx._add_progress_listener(late.append)
    ctx.report_result(100)
    checks["bounded_ordered_late_observation"] = [r.detail for r in late] == list(
        range(36, 101)
    ) and all(isinstance(r, ProgressReport) for r in late)

    ctx = ExecutionContext()

    def fail(_report: ProgressReport) -> None:
        raise RuntimeError("observer")

    ctx._add_progress_listener(fail)
    unsubscribed: list[ProgressReport] = []
    unsubscribe = ctx._add_progress_listener(unsubscribed.append)
    ctx.report_result(1)
    unsubscribe()
    unsubscribe()
    ctx.report_result(2)
    checks["listener_failure_isolation_and_unsubscribe"] = [
        r.detail for r in unsubscribed
    ] == [1]

    ctx = ExecutionContext()
    ok = not ctx.cancelled
    ctx.check_cancelled()
    ctx._request_cancel()
    ok = ok and ctx.cancelled
    try:
        ctx.check_cancelled()
        ok = False
    except CancelledError:
        pass
    checks["cancellation"] = ok

    ctx = ExecutionContext()
    event = ctx._cancel_event
    ctx._request_cancel()
    checks["cancel_event_wait"] = event.wait(1.0) and ctx._cancel_event is event

    ctx = ExecutionContext()
    ctx._request_cancel()
    checks["cancel_event_after_request"] = ctx._cancel_event.is_set()

    ctx = ExecutionContext()
    events: list[tuple[str, Any]] = []

    def first(report: ProgressReport) -> None:
        events.append(("first", report.detail))
        if report.detail == 1:
            ctx._add_progress_listener(
                lambda event: events.append(("second", event.detail))
            )

    ctx._add_progress_listener(first)
    ctx.report_result(1)
    ctx.report_result(2)
    checks["reentrant_listener_add_ordering"] = events == [
        ("first", 1),
        ("second", 1),
        ("first", 2),
        ("second", 2),
    ]

    ctx = ExecutionContext()
    ordered: list[int] = []
    fired = False

    def reenter(report: ProgressReport) -> None:
        nonlocal fired
        ordered.append(report.detail)
        if report.detail == 0 and not fired:
            fired = True
            ctx.report_result(1)

    ctx._add_progress_listener(reenter)
    ctx.report_result(0)
    replay: list[ProgressReport] = []
    ctx._add_progress_listener(replay.append)
    checks["reentrant_emit_ordering"] = ordered == [0, 1] and [
        r.detail for r in replay
    ] == [0, 1]

    started = threading.Event()
    observed: dict[str, bool] = {}

    def waiter(_ctx: ExecutionContext) -> str:
        started.set()
        observed["cancelled"] = _ctx._cancel_event.wait(5.0)
        return "done"

    handle = InlineBackend().submit(waiter, {})
    thread = threading.Thread(target=handle.result)
    thread.start()
    accepted = started.wait(5.0) and handle.cancel()
    thread.join(5.0)
    checks["inline_cancel_while_running"] = (
        accepted is True and observed.get("cancelled") is True
    )

    def emit_three(_ctx: ExecutionContext) -> int:
        for i in range(3):
            _ctx.report_progress(i / 3, f"step {i}")
        return 3

    handle = InlineBackend().submit(emit_three, {})
    progress: list[ProgressReport] = []
    handle.on_progress(progress.append)
    checks["inline_progress_ordering"] = handle.result() == 3 and [
        (r.fraction, r.message) for r in progress
    ] == [(0.0, "step 0"), (1 / 3, "step 1"), (2 / 3, "step 2")]

    return checks


def _worker_scenarios(include_resident: bool) -> dict[str, dict[str, Any]]:
    from toolregistry.executor import ExecutionContext, InlineBackend, ProgressReport

    results: dict[str, dict[str, Any]] = {}

    def record(
        name: str,
        unit: str,
        latencies: list[float],
        ops: int,
        elapsed_ns: int,
        correct: bool,
    ) -> None:
        results[name] = {
            "unit": unit,
            "samples_ns": latencies,
            "ops": ops,
            "elapsed_ns": elapsed_ns,
            "correct": correct,
        }

    latencies, ops, elapsed = _measure_batch(
        lambda batch: [ExecutionContext() for _ in range(batch)], 500
    )
    record("ctx_alloc", "context/s", latencies, ops, elapsed, True)

    ctx = ExecutionContext()
    latencies, ops, elapsed = _measure_batch(
        lambda batch: [ctx.cancelled for _ in range(batch)], 1000
    )
    record("cancelled_poll", "check/s", latencies, ops, elapsed, True)

    ctx = ExecutionContext()
    latencies, ops, elapsed = _measure_batch(
        lambda batch: [ctx.report_progress(0.5, "half") for _ in range(batch)],
        500,
    )
    check = ExecutionContext()
    for i in range(100):
        check.report_result(i)
    observed: list[ProgressReport] = []
    check._add_progress_listener(observed.append)
    check.report_result(100)
    record(
        "report_unobserved",
        "report/s",
        latencies,
        ops,
        elapsed,
        [r.detail for r in observed] == list(range(36, 101)),
    )

    observed_count = [0]

    def observer(_report: ProgressReport) -> None:
        observed_count[0] += 1

    ctx = ExecutionContext()
    ctx._add_progress_listener(observer)
    warmup = 3
    latencies, ops, elapsed = _measure_batch(
        lambda batch: [ctx.report_progress(0.5, "half") for _ in range(batch)],
        500,
        warmup=warmup,
    )
    record(
        "report_observed",
        "report/s",
        latencies,
        ops,
        elapsed,
        observed_count[0] == (warmup + MICRO_SAMPLES) * 500,
    )

    samples: list[float] = []
    expected = list(range(64))
    late_correct = True
    for _ in range(MICRO_SAMPLES):
        check_ctx = ExecutionContext()
        for item in expected:
            check_ctx.report_result(item)
        seen: list[ProgressReport] = []
        start = time.perf_counter_ns()
        check_ctx._add_progress_listener(seen.append)
        samples.append(float(time.perf_counter_ns() - start))
        if [r.detail for r in seen] != expected or not all(
            isinstance(r, ProgressReport) for r in seen
        ):
            late_correct = False
    record(
        "late_observe_64",
        "attach/s",
        samples,
        len(samples),
        int(sum(samples)),
        late_correct,
    )

    def with_ctx(x: int, _ctx: ExecutionContext) -> int:
        return x

    backend = InlineBackend()

    def inline_batch(batch: int) -> None:
        for _ in range(batch):
            backend.submit(with_ctx, {"x": 7}).result()

    latencies, ops, elapsed = _measure_batch(inline_batch, 50)
    record("inline_ctx_no_progress", "call/s", latencies, ops, elapsed, True)

    def emit_sixteen(_ctx: ExecutionContext) -> int:
        for i in range(16):
            _ctx.report_progress(i / 16, "step")
        return 16

    valid = InlineBackend().submit(emit_sixteen, {})
    valid_events: list[ProgressReport] = []
    valid.on_progress(valid_events.append)
    valid_correct = valid.result() == 16 and len(valid_events) == 16

    def progress_batch(batch: int) -> None:
        for _ in range(batch):
            handle = backend.submit(emit_sixteen, {})
            handle.on_progress(_noop)
            handle.result()

    latencies, ops, elapsed = _measure_batch(progress_batch, 20)
    record(
        "inline_progress_16",
        "call/s",
        latencies,
        ops,
        elapsed,
        valid_correct,
    )

    if include_resident:
        from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

        resident = _DirectResidentWorkerBackend({"echo": _echo, "emit": _emit})
        try:
            for n in (0, 16, 64):
                for _ in range(10):
                    resident._submit_registered("emit", {"n": n}).result(10)
                check_handle = resident._submit_registered("emit", {"n": n})
                check_events: list[ProgressReport] = []
                check_handle.on_progress(check_events.append)
                check_ok = check_handle.result(10) == n and [
                    r.detail for r in check_events
                ] == list(range(n))
                samples = []
                for _ in range(RESIDENT_SAMPLES):
                    start = time.perf_counter_ns()
                    handle = resident._submit_registered("emit", {"n": n})
                    handle.on_progress(_noop)
                    result = handle.result(10)
                    samples.append(float(time.perf_counter_ns() - start))
                    if result != n:
                        check_ok = False
                record(
                    f"resident_emit_{n}",
                    "call/s",
                    samples,
                    len(samples),
                    int(sum(samples)),
                    check_ok,
                )
        finally:
            resident.shutdown()
    return results


def _noop(_report: Any) -> None:
    pass


def _worker_main(src: str, skip_resident: bool) -> int:
    import toolregistry

    expected = (Path(src) / "src" / "toolregistry").resolve()
    actual = Path(toolregistry.__file__).resolve()
    if expected not in actual.parents:
        print(
            f"worker imported {actual}, expected under {expected}",
            file=sys.stderr,
        )
        return 2
    correctness = _worker_correctness()
    scenarios = _worker_scenarios(not skip_resident)
    for name, data in scenarios.items():
        if not data.pop("correct"):
            correctness[f"scenario:{name}"] = False
        else:
            correctness[f"scenario:{name}"] = True
    print(
        json.dumps(
            {
                "module": str(actual),
                "python": sys.version.split()[0],
                "correctness": correctness,
                "scenarios": scenarios,
            }
        )
    )
    return 0


def _tree_src(path: str) -> Path:
    src = Path(path).resolve() / "src"
    if not (src / "toolregistry").is_dir():
        raise SystemExit(f"{path} is not a toolregistry source tree")
    return src


def _run_worker(
    script: Path,
    src: Path,
    *,
    skip_resident: bool,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src)
    command = [sys.executable, str(script), "--worker", "--src", str(src.parent)]
    if skip_resident:
        command.append("--skip-resident")
    proc = subprocess.run(
        command,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"worker failed for {src}: rc={proc.returncode}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"worker for {src} printed non-JSON:\n{proc.stdout}\n{proc.stderr}"
        ) from exc


def _orchestrator_main(args: argparse.Namespace) -> int:
    script = Path(__file__).resolve()
    baseline_src = _tree_src(args.baseline_src)
    candidate_src = _tree_src(args.candidate_src)
    if args.cpu is not None:
        try:
            os.sched_setaffinity(0, {args.cpu})
        except (AttributeError, OSError) as exc:
            raise SystemExit(f"cannot pin to CPU {args.cpu}: {exc}") from exc

    runs: list[tuple[str, dict[str, Any]]] = []
    for round_index in range(args.rounds):
        order = (
            [("baseline", baseline_src), ("candidate", candidate_src)]
            if round_index % 2 == 0
            else [("candidate", candidate_src), ("baseline", baseline_src)]
        )
        for label, src in order:
            print(
                f"round {round_index + 1}/{args.rounds}: {label} {src}",
                file=sys.stderr,
                flush=True,
            )
            runs.append(
                (
                    label,
                    _run_worker(
                        script,
                        src,
                        skip_resident=args.skip_resident,
                    ),
                )
            )

    aggregate: dict[str, dict[str, Any]] = {"baseline": {}, "candidate": {}}
    correctness: dict[str, dict[str, bool]] = {"baseline": {}, "candidate": {}}
    modules: dict[str, str] = {}
    for label, run in runs:
        modules[label] = run["module"]
        for name, ok in run["correctness"].items():
            correctness[label][name] = correctness[label].get(name, True) and bool(ok)
        for name, data in run["scenarios"].items():
            target = aggregate[label].setdefault(
                name,
                {
                    "unit": data["unit"],
                    "samples_ns": [],
                    "ops": 0,
                    "elapsed_ns": 0,
                },
            )
            target["samples_ns"].extend(data["samples_ns"])
            target["ops"] += data["ops"]
            target["elapsed_ns"] += data["elapsed_ns"]

    scenarios = list(aggregate["baseline"])
    header = (
        f"{'scenario':<24} {'base P50':>11} {'base P95':>11} "
        f"{'cand P50':>11} {'cand P95':>11} {'P50 gain':>9} "
        f"{'base ops/s':>12} {'cand ops/s':>12} {'thr gain':>9} "
        f"{'unit':<11} {'correct':>7}"
    )
    print(header)
    print("-" * len(header))
    all_correct = True
    for name in scenarios:
        base = aggregate["baseline"][name]
        cand = aggregate["candidate"][name]
        base_p50 = _percentile(base["samples_ns"], 0.50)
        base_p95 = _percentile(base["samples_ns"], 0.95)
        cand_p50 = _percentile(cand["samples_ns"], 0.50)
        cand_p95 = _percentile(cand["samples_ns"], 0.95)
        base_thr = base["ops"] / (base["elapsed_ns"] / 1e9)
        cand_thr = cand["ops"] / (cand["elapsed_ns"] / 1e9)
        gain = base_p50 / cand_p50 if cand_p50 else float("inf")
        thr_gain = cand_thr / base_thr if base_thr else float("inf")
        ok = all(v for v in correctness["baseline"].values()) and all(
            v for v in correctness["candidate"].values()
        )
        all_correct = all_correct and ok
        print(
            f"{name:<24} {_format_latency(base_p50):>11} "
            f"{_format_latency(base_p95):>11} {_format_latency(cand_p50):>11} "
            f"{_format_latency(cand_p95):>11} {gain:>8.2f}x "
            f"{base_thr:>12.1f} {cand_thr:>12.1f} {thr_gain:>8.2f}x "
            f"{base['unit']:<11} {'ok' if ok else 'FAIL':>7}"
        )

    baseline_checks = correctness["baseline"]
    candidate_checks = correctness["candidate"]
    failed = [
        name
        for name in sorted(set(baseline_checks) | set(candidate_checks))
        if not baseline_checks.get(name) or not candidate_checks.get(name)
    ]
    print()
    print(
        f"host={os.uname().nodename} python={runs[0][1]['python']} "
        f"rounds={args.rounds} baseline={modules['baseline']} "
        f"candidate={modules['candidate']} cpu={args.cpu}"
    )
    print(
        f"correctness: {len(baseline_checks)} checks baseline, "
        f"{len(candidate_checks)} checks candidate, "
        f"{'all passed' if not failed else 'FAILED: ' + ', '.join(failed)}"
    )
    return 0 if all_correct and not failed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--src", help=argparse.SUPPRESS)
    parser.add_argument("--skip-resident", action="store_true")
    parser.add_argument("--baseline-src")
    parser.add_argument("--candidate-src")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--cpu", type=int)
    args = parser.parse_args(argv)
    if args.worker:
        if not args.src:
            parser.error("--worker requires --src")
        return _worker_main(args.src, args.skip_resident)
    if not args.baseline_src or not args.candidate_src:
        parser.error("--baseline-src and --candidate-src are required")
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    return _orchestrator_main(args)


if __name__ == "__main__":
    raise SystemExit(main())

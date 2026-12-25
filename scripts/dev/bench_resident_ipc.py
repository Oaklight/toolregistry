"""Benchmark resident-worker IPC round trips.

Run ``compare`` on one host to alternate a baseline checkout and a candidate
checkout in separate processes and report per-case latency and throughput.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

CASES = (
    ("echo_1MiB", "echo", 1024 * 1024, 40),
    ("send_1MiB", "sink", 1024 * 1024, 40),
    ("recv_1MiB", "source", 1024 * 1024, 40),
    ("echo_64KiB", "echo", 64 * 1024, 60),
    ("echo_64B", "echo", 64, 120),
)


def _payload(size: int) -> bytes:
    block = bytes(range(256))
    return (block * (size // 256 + 1))[:size]


def _make_tools():
    def echo(payload):
        return payload

    def sink(payload):
        return len(payload)

    def source(size):
        return _payload(size)

    def progress(_ctx):
        for index in range(20):
            _ctx.report_result({"index": index})
        return "done"

    return {
        "echo": echo,
        "sink": sink,
        "source": source,
        "progress": progress,
    }


def _run(args: argparse.Namespace) -> None:
    import toolregistry.executor._direct_ipc as ipc
    from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend

    backend = _DirectResidentWorkerBackend(_make_tools())
    results = {
        "label": args.label,
        "python": sys.version.split()[0],
        "module": ipc.__file__,
        "cases": {},
    }
    try:
        # Warm every tool so process start and callable import are excluded.
        for _, tool_name, size, _ in CASES:
            if tool_name == "echo":
                value = _payload(size)
                assert (
                    backend._submit_registered(tool_name, {"payload": value}).result(30)
                    == value
                )
            elif tool_name == "sink":
                value = _payload(size)
                assert backend._submit_registered(tool_name, {"payload": value}).result(
                    30
                ) == len(value)
            else:
                value = backend._submit_registered(tool_name, {"size": size}).result(30)
                assert value == _payload(size)
        events = []
        handle = backend._submit_registered("progress", {})
        handle.on_progress(lambda event: events.append(event.detail))
        assert handle.result(30) == "done"
        assert events == [{"index": i} for i in range(20)]

        for case_name, tool_name, size, count in CASES:
            samples = []
            digest = None
            for _ in range(count):
                value = _payload(size)
                if tool_name in ("echo", "sink"):
                    kwargs = {"payload": value}
                else:
                    kwargs = {"size": size}
                start = time.perf_counter_ns()
                handle = backend._submit_registered(tool_name, kwargs)
                result = handle.result(30)
                elapsed = time.perf_counter_ns() - start
                if tool_name == "echo":
                    assert result == value
                    digest = hashlib.sha256(result).hexdigest()
                elif tool_name == "sink":
                    assert result == size
                else:
                    assert result == value
                    digest = hashlib.sha256(result).hexdigest()
                samples.append(elapsed / 1e6)
            results["cases"][case_name] = {
                "samples_ms": samples,
                "digest": digest,
            }
    finally:
        backend.shutdown(wait=True)
    output = Path(args.output)
    output.write_text(json.dumps(results), encoding="utf-8")


def _percentile(ordered: list[float], fraction: float) -> float:
    index = round(fraction * (len(ordered) - 1))
    return ordered[min(len(ordered) - 1, max(0, index))]


def _summarize(
    label: str, values: list[float], payload_bytes: int, one_way: int
) -> dict[str, float]:
    ordered = sorted(values)
    p50 = _percentile(ordered, 0.5)
    p95 = _percentile(ordered, 0.95)
    bytes_exchanged = payload_bytes * 2 if one_way == 2 else payload_bytes
    return {
        "label": label,
        "n": len(values),
        "p50_ms": p50,
        "p95_ms": p95,
        "p50_calls_s": 1000.0 / p50,
        "p95_calls_s": 1000.0 / p95,
        "p50_mib_s": bytes_exchanged / (p50 / 1000.0) / (1024 * 1024),
        "median_ms": statistics.median(values),
    }


def _compare(args: argparse.Namespace) -> None:
    base = Path(args.base).resolve()
    mod = Path(args.mod).resolve()
    script = Path(__file__).resolve()
    raw: dict[str, dict[str, list[float]]] = {"base": {}, "mod": {}}
    metadata: dict[str, dict] = {}
    digests: dict[str, dict[str, str]] = {"base": {}, "mod": {}}
    for round_index in range(args.rounds):
        pair = ["base", "mod"] if round_index % 2 == 0 else ["mod", "base"]
        roots = {"base": base, "mod": mod}
        for variant in pair:
            out = Path(f"/tmp/ipc_bench_{variant}_{round_index}.json")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(roots[variant] / "src")
            subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "run",
                    "--label",
                    variant,
                    "--output",
                    str(out),
                ],
                env=env,
                check=True,
            )
            data = json.loads(out.read_text(encoding="utf-8"))
            metadata[variant] = {"python": data["python"], "module": data["module"]}
            for case_name, case in data["cases"].items():
                raw[variant].setdefault(case_name, []).extend(case["samples_ms"])
                if case["digest"] is not None:
                    digests[variant][case_name] = case["digest"]
    assert metadata["base"]["module"].startswith(str(base / "src")), metadata
    assert metadata["mod"]["module"].startswith(str(mod / "src")), metadata
    sizes = {
        "echo_1MiB": (1024 * 1024, 2),
        "send_1MiB": (1024 * 1024, 1),
        "recv_1MiB": (1024 * 1024, 1),
        "echo_64KiB": (64 * 1024, 2),
        "echo_64B": (64, 2),
    }
    report = {
        "metadata": metadata,
        "rounds": args.rounds,
        "digests_match": {
            case: digests["base"].get(case) == digests["mod"].get(case)
            for case in raw["base"]
        },
        "cases": {},
    }
    for case_name, _tool, _size, _count in CASES:
        payload_bytes, one_way = sizes[case_name]
        base_summary = _summarize(
            "base", raw["base"][case_name], payload_bytes, one_way
        )
        mod_summary = _summarize("mod", raw["mod"][case_name], payload_bytes, one_way)
        report["cases"][case_name] = {
            "base": base_summary,
            "mod": mod_summary,
            "p50_speedup": base_summary["p50_ms"] / mod_summary["p50_ms"],
            "p95_speedup": base_summary["p95_ms"] / mod_summary["p95_ms"],
        }
    print(json.dumps(report, indent=2))
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--label", required=True)
    run_parser.add_argument("--output", required=True)
    run_parser.set_defaults(func=_run)
    compare_parser = sub.add_parser("compare")
    compare_parser.add_argument("--base", required=True)
    compare_parser.add_argument("--mod", required=True)
    compare_parser.add_argument("--rounds", type=int, default=5)
    compare_parser.add_argument("--output")
    compare_parser.set_defaults(func=_compare)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

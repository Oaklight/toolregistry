"""Run resident IPC latency and bounded progressive observation benchmarks."""

import statistics
import time

from toolregistry.executor._resident_worker import _DirectResidentWorkerBackend


def echo(x):
    return x


def emit(n, _ctx):
    for i in range(n):
        _ctx.report_result(i)
    return n


def main():
    backend = _DirectResidentWorkerBackend({"echo": echo, "emit": emit})
    try:
        for size in (1, 4096, 1048576):
            args = {"x": b"x" * size}
            for _ in range(30):
                backend._submit_registered("echo", args).result(10)
            samples = []
            for _ in range(300):
                start = time.perf_counter_ns()
                assert backend._submit_registered("echo", args).result(10) == args["x"]
                samples.append((time.perf_counter_ns() - start) / 1000)
            print(
                size,
                "bytes P50/P95 us",
                statistics.median(samples),
                sorted(samples)[284],
            )
        for n in (0, 16, 64):
            start = time.perf_counter()
            for _ in range(300):
                handle = backend._submit_registered("emit", {"n": n})
                handle.on_progress(lambda event: None)
                assert handle.result(10) == n
            print(n, "events/call; calls/s", 300 / (time.perf_counter() - start))
    finally:
        backend.shutdown()


if __name__ == "__main__":
    main()

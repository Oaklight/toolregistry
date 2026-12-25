# Execution contract and release acceptance

ExecutionEngine owns Core routing and backend resources. Callable kind, placement
and completion are independent. Embedded inline calls remain available; native
coroutines use a persistent loop unless explicit placement or affinity requires
otherwise. Server owns protocol framing and access control; its route executor
currently retains its own thread pool and admission controls.

ExecutionHandle supports result observation and cancellation. A wait timeout
does not imply cancellation. Cooperative cancellation requires a participating
tool; a resident worker can be terminated on an execution deadline. Unknown
worker outcomes are never replayed. Detached workers release scheduling capacity,
not physical resources; resident state is not migrated.

ExecutionContext supports progress and partial results. Observers are synchronous:
keep callbacks short, do not wait on the same handle, and unsubscribe when done.
Late observation retains at most 64 events, not a byte budget. Partial results
are not a durable or lossless log. OpenAPI SSE uses a bounded queue with gap
events and a terminal result/error. MCP progress uses a progress token and
session delivery; arbitrary partial results are not standard MCP notifications.
No independent virtual environment provisioning or security sandbox is implied.

## Acceptance and measurement

Final release-master validation ran on lambda10 only. Core `e63d325` passed
2606 tests with 16 skipped. Server PR #316 (`43328fa`, squash-merged as
`ac68672`) passed 2380 tests with 57 skipped against that Core master; its
Core-master canary passed 278 tests with 4 skipped. The targeted real SSE
disconnect, overflow, progress, async and cancellation scenario passed five
consecutive runs (35/35). Logs are preserved under
`/tmp/tr-pr316-acceptance-e63d325-43328fa` on lambda10.

Controlled same-host A/B microbenchmarks used alternating baseline/candidate
order, fresh processes and the scripts under `scripts/dev/`:

- Final-tree comparison, baseline `0acbbf7` (immediately before #542) and
  candidate `e63d325`, lambda10 Python 3.10.12, 3 alternating rounds:
  `bench_resident_ipc.py` measured 1 MiB echo/send/receive P50 speedups of
  1.917x/1.522x/1.556x; 64 KiB and 64 B echo were 1.098x/1.023x. All result
  digests matched. `bench_direct_ipc.py` measured 1.047x/1.072x/1.047x median
  throughput for echo/timed echo/echo with ID; all lifecycle checks passed.
  `bench_progress.py` measured 0.97x-1.06x P50 latency ratios across context,
  observation, inline and resident scenarios; all 19 checks passed on both
  trees. Raw reports are under `/tmp/tr-core-0.23.0-bench` on lambda10.
- Earlier isolated optimization comparisons (#541-#543, baseline `04d43b5`)
  measured resident dispatch throughput gains up to 2.394x for timed echo,
  context allocation P50 latency reduction up to 20.57x, and 1 MiB resident IPC
  round-trip gains up to 2.83x. These explain the individual changes but are
  not cumulative final-tree measurements.
- The framed transport retains at most 8 MiB per send/receive buffer and
  releases larger temporary buffers. `test_ipc_channel_releases_large_buffers`
  and a 9 MiB lambda10 smoke check verify the bound; this is a buffer-retention
  check, not a claim about total process RSS.

These are snapshot-specific microbenchmarks, not end-to-end production claims
or a single cumulative benchmark of the final tree. Downstream integrations
are not release gates.

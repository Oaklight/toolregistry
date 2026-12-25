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

Run tests and benchmarks on lambda10. The release-master editable installation
passed 355 Core tests (3 fork-specific skips) and 112 Server tests. Additional
fault injection tests cover progress before process death, recovery and no replay.
Server tests cover actual HTTP disconnect and queue overflow.

Run the reproducible resident microbenchmark:
`python scripts/dev/bench_execution.py`. It warms up 30 calls, measures 300
sequential round trips per payload, then measures 300 calls with 0/16/64 events.
A lambda10 run measured P50 276/323/8552 us for 1 B/4 KiB/1 MiB, and
2860/1143/593 calls/s respectively for 0/16/64 events. These are single-run
measurements; earlier measurements used different snapshots and conditions.
The apparent regression warrants controlled A/B measurement before claiming
a performance improvement. Downstream integrations are not release gates.

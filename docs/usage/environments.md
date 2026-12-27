# Managed Target Environments

ToolRegistry can execute tools in a **separate, isolated Python interpreter**
while keeping registration, schema generation, permissions, logging and
Programmatic Tool Calling (PTC) in the host process. A target environment is
an ordinary virtual environment whose installed packages never need
ToolRegistry or any SDK, and whose modules are never imported into the host.

This page covers the public `toolregistry.environment` API, the worker boundary
and protocol semantics, worker budgets and pooling, cross-environment PTC, and
direct `ExecutionContext` bridging. Provisioning managed virtual environments
and their durable lifecycle (`EnvironmentStore`, `EnvironmentProvisioner`,
`EnvironmentLifecycle`, the Admin API and the **Environments** tab) live in
[`toolregistry-server`](https://toolregistry-server.readthedocs.io/).

## How it fits together

```
ToolRegistry / ExecutionEngine (host process)
    ├── register_discovered_tools(...)      # binds admitted Tool objects
    ├── ExecutionContext bridging           # progress / cancel / deadline
    └── environment worker group            # one group per (environment, generation)
            │  pinned to environment_id + generation_id + interpreter path
            ▼
   <target interpreter> -I <absolute stdlib bootstrap> --fd N --generation G
            └── strict JSON framed IPC over a dedicated channel
```

- The host **never imports** target modules. Discovery, schema generation and
  calls all run in the target interpreter.
- The target needs no ToolRegistry package and no SDK: the bootstrap is a
  stdlib-only script loaded by absolute path with `-I` (isolated mode).
- Every tool carries an immutable [`EnvironmentTarget`](../api/core/environment.md)
  snapshot: `environment_id`, `generation_id`, absolute `interpreter`
  (venv symlinks preserved), `source_id`, `module`, `qualname`, `schema` and
  `tool_id`.
- The environment contract is version 1 (see the V0 contract,
  `design/v0/README.md` in the core repository).

## Installation and prerequisites

The environment integration is part of `toolregistry` itself; no extra is
required in either the host or the target.

- The host needs an absolute path to the target interpreter. Never resolve
  venv symlinks: venv scripts and layout embed the symlinked prefix.
- The target interpreter must be runnable with `-I`. Its standard library is
  all the bootstrap needs.
- Target callables are ordinary Python functions, static methods, class
  methods or instance methods. Parameter schemas are generated only for
  JSON-native annotations; unsupported signatures are reported as
  diagnostics before registration (there are no generated semantic adapters).

## Discovering and registering tools

The host talks to the target interpreter through `EnvironmentWorker`, and
uses the `discover()` / `select_tools()` / `register_discovered_tools()`
helpers to move from a module name to registered tools.

```python
from toolregistry import ToolRegistry
from toolregistry.api import ExecutionEngine
from toolregistry.environment import (
    EnvironmentWorker,
    discover,
    register_discovered_tools,
    select_tools,
)

engine = ExecutionEngine()
registry = ToolRegistry(engine=engine)
interpreter = "/opt/envs/analysis/venv/bin/python"  # absolute, symlinks preserved

with EnvironmentWorker(
    interpreter,
    generation_id="gen-2026-12-26",
    required_capabilities=("call", "discover"),
) as worker:
    result = discover(worker, "data_tools", selection=["summarize", "aggregate"])
    tools = select_tools(result, selected=["summarize", "aggregate"])

registered = register_discovered_tools(
    registry,
    engine,
    tools,
    environment_id="env-analysis",
    generation_id="gen-2026-12-26",
    interpreter=interpreter,
    module="data_tools",
    qualname=None,
    selection=["summarize", "aggregate"],
)
print([tool.name for tool in registered])
```

`EnvironmentWorker` is a context manager: entering it calls `start()`, which
launches the target bootstrap, validates the first `hello` frame against the
launch expectations (`expected_prefix`, `expected_python_version`,
`generation_id`, protocol version and advertised capabilities) and returns
the worker; exiting it calls `close(wait=True)` and always cleans up. A
handshake mismatch raises `EnvironmentHandshakeError`.

| `EnvironmentWorker` member | Purpose |
|----------------------------|---------|
| `start()` / `close(wait=True)` | Launch and validate the worker, or shut it down (idempotent) |
| `discover(payload, *, timeout=None)` | Forward a discovery payload unchanged and return the target reply |
| `call(module, qualname, arguments, *, tool_id=None, source_id=None, execution_id=None, timeout=None, queue_timeout=None, execution_timeout=None)` | Submit one call; returns an `EnvironmentExecutionHandle` |
| `hello`, `started`, `alive`, `is_usable()` | Worker state |
| `lost_detail`, `diagnostics()`, `stderr_tail`, `stdout_tail` | Worker-loss diagnostics and bounded output tails |

The worker accepts these constructor options: `bootstrap_path`,
`expected_prefix`, `expected_python_version`,
`required_capabilities` (default `("call",)`),
`handshake_timeout` (10 s), `cancel_grace` (1 s), `shutdown_grace` (1 s) and
`max_frame_bytes` (`MAX_FRAME_BYTES`, 16 MiB).

### Discovery and selection

Discovery uses a strict payload with `module` (required), optional `qualname`
and optional `selection` (explicit callable names relative to the inspected
target). `discover(client, module, qualname=..., selection=...)` builds the
payload with `build_discovery_payload()`, asks the worker and validates the
reply with `parse_discovery_payload()`. A raw payload path is equivalent:

```python
from toolregistry.environment import (
    build_discovery_payload,
    parse_discovery_payload,
    select_tools,
)

payload = worker.discover(build_discovery_payload("data_tools", qualname="Tools"))
result = parse_discovery_payload(payload)
tools = select_tools(result, selected=["summarize"])
```

Discovery runs in the target interpreter, never in the host. It inspects only
— callables are not executed and classes are not instantiated. It returns:

- the standard distribution inventory for the module's top-level package;
- the module file;
- public module functions defined in the module;
- static/class/instance methods of selected classes;
- callable instances or explicit function qualnames.

`select_tools(result, selected=...)` accepts `None` to select every
discovered callable, or an explicit list of names. Every selected callable must
be supported; duplicate, unknown or unsupported selections raise
`DiscoveryError` with `.code`, `.path` and `.diagnostics`.

Each callable descriptor is a `DiscoveredTool` with `name`, `qualname`, `kind`
(`function`, `method`, `staticmethod`, `classmethod`, `callable`),
`resolution` (`attribute` or `instance_method`), `description`, `is_async`,
`parameters` (JSON Schema), optional `output_schema`, and structured
diagnostics. Instance methods are resolved as `Class.method`: the target
worker lazily constructs and caches one owner instance per worker process and
binds `self`; that cache dies with the worker, and an explicit `affinity=` on
the engine submission keeps stateful calls on one worker.

Supported annotations are JSON-native only: primitives (`bool`, `int`, `float`,
`str`), `list`/`Sequence`, `dict[str, T]`/`Mapping[str, T]`, `Literal`,
`TypedDict`, `Annotated` constraints/description, `NewType`, type
aliases/`Final`, unions/`Optional` and `Any`. A parameter named `_ctx` is
excluded from the generated schema (like embedded tools) and is injected by
the worker for cooperative cancellation and progress.

Discovery diagnostics use `{"code", "message", "path", "severity"}` where
`path` is a list of segments and `severity` is `"error"` or `"warning"`.
Error-level diagnostics block registration of that callable; warnings are
informational.

| Diagnostic code | Meaning |
|-----------------|---------|
| `invalid_payload` | Malformed discovery request |
| `import_error` | The target module could not be imported |
| `unknown_qualname`, `unknown_selection` | Unknown attribute or selection name |
| `no_public_callables` | Nothing callable was found |
| `unsupported_parameter_kind` | Positional-only, `*args` or `**kwargs` parameters |
| `unsupported_signature` | Signature cannot be described |
| `unsupported_annotation`, `unresolved_annotation` | Non-JSON-native or unresolvable annotation |
| `unsupported_default` | Default value is not JSON-native (object, non-finite, tuple, cycle) |
| `unsupported_callable` | Non-constructible class or unsupported callable |
| `missing_annotation` (warning) | Parameter has no annotation |
| `unsupported_return_annotation` (warning) | Return annotation cannot be derived |

### Identity: `compute_source_id` and `compute_tool_id`

Core and Server agree on stable identities computed from a canonical JSON
encoding (SHA-256):

- `compute_source_id(environment_id=..., module=..., qualname=..., selection=...)`
  returns `src_<hex>`. Selection order and duplicates do not affect the
  result; `None` and an empty/duplicate list are canonicalised.
- `compute_tool_id(source_id, export)` returns `tool_<hex>` for one selected
  export (for example `"summarize"` or `"Tools.run"`).

### `register_discovered_tools`

`register_discovered_tools(registry, engine, tools, *, environment_id,
generation_id, interpreter, module, qualname=None, selection=None,
source_id=None, namespace=None, allow_replace=False, max_workers=1,
expected_prefix=None, expected_python_version=None,
required_capabilities=("call",))` validates the binding inputs, registers the
worker group on the engine, then registers one `Tool` per descriptor.

- `interpreter` must be an absolute path.
- `source_id` is computed when omitted, using `selection` or the selected tool
  names.
- Each tool has `metadata.source == "environment"`, `metadata.source_detail`
  describing the source/environment/generation, and `metadata.extra` carrying
  `environment_id`, `generation_id`, `interpreter`, `source_id`, `module`,
  `qualname`, `tool_id`, a deep copy of the normalized `schema`,
  `diagnostics`, and optional `output_schema`.
- Input validation failures raise `EnvironmentRegistrationError` with `.code`
  and `.path`.

### `EnvironmentTarget`

`EnvironmentTarget` is the immutable per-tool snapshot:

```python
from toolregistry.environment import EnvironmentTarget

target = EnvironmentTarget(
    environment_id="env-analysis",
    generation_id="gen-2026-12-26",
    interpreter="/opt/envs/analysis/venv/bin/python",
    source_id="src_...",
    module="data_tools",
    qualname="summarize",
    schema={"type": "object", "properties": {"query": {"type": "string"}}},
    tool_id="tool_...",
)
```

`interpreter` must be absolute and is never resolved (venv symlinks are
preserved). `schema` is validated as strict JSON and deep-copied. A call is
pinned to the target's `(environment_id, generation_id)` group and its
interpreter snapshot; a missing group or a mismatched interpreter snapshot is
rejected rather than retargeted.

### `EnvironmentExecutionHandle`

`EnvironmentExecutionHandle` implements the `ExecutionHandle` protocol:
`execution_id`, `cancel()`, `status()`, `result(timeout=None)`,
`result_async(timeout=None)` and `on_progress(callback)`. Worker progress and
chunk replies are emitted as `ProgressReport` objects (fraction, message,
detail, kind); `on_progress` returns an unsubscribe callback. A worker-reported
failure raises `EnvironmentCallError`; a worker loss raises
`EnvironmentWorkerLost` before dispatch or `EnvironmentUnknownOutcome` after
dispatch (never replayed). Late events after a terminal state are ignored.

### Errors

All environment boundary errors derive from `EnvironmentError` except
`EnvironmentQueueFull`:

| Error | Attributes | When |
|-------|------------|------|
| `EnvironmentProtocolError` | `.outcome_unknown` | Malformed, oversized, duplicate, non-monotonic, duplicate-terminal or unknown-id framing/protocol failure |
| `EnvironmentHandshakeError` | inherits protocol error | `hello` does not match launch expectations or required capabilities |
| `EnvironmentValueError` | `.path` | A value violates the strict JSON boundary contract |
| `EnvironmentCallError` | `.code`, `.message`, `.path`, `.exception_type` | Structured target error; also `instance_error`, `discovery_error`, `discovery_unavailable` |
| `EnvironmentWorkerLost` | — | Worker lost before an outcome was produced |
| `EnvironmentUnknownOutcome` | inherits `EnvironmentWorkerLost` | Worker lost after dispatch; side effects are unknown (never replayed) |
| `EnvironmentAffinityLost` | inherits `EnvironmentWorkerLost` | A stateful affinity binding was invalidated by worker loss |
| `EnvironmentQueueFull` | — | Non-waiting worker budget admission was exhausted |

## Worker boundary and protocol

### Launch and framing

The host launches the target interpreter explicitly:

```
<interpreter> -I <absolute path to bootstrap> --fd <socket fd> --generation <generation_id>
```

- `-I` runs Python in isolated mode, so user site-packages and `PYTHONPATH`
  do not leak into the target; no SDK is installed there.
- The bootstrap is loaded by absolute path and imports ToolRegistry types
  only on the host side (`if __name__ != "__main__"`).
- Communication uses a dedicated bidirectional channel (socketpair); stdout
  and stderr are drained separately into bounded tails for diagnostics.
- Each frame is a four-byte unsigned big-endian length followed by a UTF-8
  JSON object. Zero lengths and lengths above `MAX_FRAME_BYTES` (16 MiB) are
  rejected before allocation. Reads are exact; malformed frames, duplicate
  keys, non-objects, non-finite numbers and invalid envelopes are rejected.

### Handshake

The first frame from the target is `hello`, with `request_id` `None`:

```json
{
  "protocol": 1,
  "python_version": "3.12.10",
  "prefix": "/opt/envs/analysis/venv",
  "generation": "gen-2026-12-26",
  "capabilities": ["call", "cancel", "discover"]
}
```

The host verifies protocol version (`PROTOCOL_VERSION = 1`), Python version,
prefix, generation and required capabilities before accepting any call.
Mismatches fail with `EnvironmentHandshakeError` and explicit diagnostics.
`DEFAULT_REQUIRED_CAPABILITIES` is `("call",)`; discovery requires
`("call", "discover")`.

### Envelope and message types

Every frame is `{"type": str, "request_id": str | null, "payload": object}`.
Only `hello` has a `null` `request_id`; all other frames carry a non-empty
string.

| Direction | `type` | Meaning |
|-----------|--------|---------|
| Host → target | `discover` | Forward a strict JSON discovery payload to the target discovery module |
| Host → target | `call` | Invoke `module` / optional `qualname` with strict JSON `arguments` |
| Host → target | `cancel` | Request cooperative cancellation of a call |
| Host → target | `shutdown` | Stop the worker |
| Target → host | `progress` | Progress update; carries `sequence` |
| Target → host | `chunk` | Incremental chunk update; carries `sequence` |
| Target → host | `result` | Exactly one terminal success reply |
| Target → host | `error` | Exactly one terminal error reply: `code`, `message`, optional `path` and `exception_type` |
| Target → host | `cancelled` | Exactly one terminal cancelled reply |

For one call, `progress` and `chunk` replies carry a strictly increasing
integer `sequence`, followed by exactly one terminal `result`, `error` or
`cancelled`. A second terminal reply, an unknown id or a non-monotonic
sequence is a protocol violation.

### Values: strict JSON only

The target boundary accepts only JSON-native values: `null`, booleans,
integers, finite floats, strings, arrays (tuples normalise to arrays) and
string-keyed objects. Cycles, non-finite floats, implicit key coercion and
unsupported objects are rejected with a rooted path (`$`, `$.field`,
`$[0].key`) before anything crosses the boundary.

Handles (`EnvironmentExecutionHandle`) stay host-side and are never sent to a
worker. Live state is never migrated: stateful calls use an explicit
`affinity=` on the engine submission, and a lost worker invalidates that
affinity (`EnvironmentAffinityLost`).

### Deadlines, progress, cancellation and worker loss

- **Deadlines are host-owned.** The host sends the remaining duration with a
  call; `queue_timeout` bounds waiting for worker capacity, while
  `timeout`/`execution_timeout` bound the call. When submitted through
  `ExecutionEngine`, a per-call `timeout` is also used as the worker-owned
  execution deadline when no separate `execution_timeout` is supplied; a PTC
  scope may supply an earlier remaining deadline.
- **Progress** arrives as ordered `progress`/`chunk` replies and is surfaced
  through `ProgressReport` via the handle's `on_progress` or a bridged
  `ExecutionContext`. Target functions can accept the injected `_ctx`
  parameter (`_ctx.cancelled`, `_ctx.check_cancelled()`,
  `_ctx.report_progress(...)`, `_ctx.report_result(...)`) without importing
  ToolRegistry.
- **Cancellation** sends a cooperative `cancel` request and waits a bounded
  `cancel_grace`. An unresponsive worker is retired after the grace; a
  dispatched call then reports `EnvironmentUnknownOutcome` and is **never
  replayed**.
- **Worker loss / protocol failure** on EOF or framing failure fails every
  unfinished handle and distinguishes loss before dispatch
  (`EnvironmentWorkerLost`) from loss after dispatch
  (`EnvironmentUnknownOutcome`, `.outcome_unknown = True`). There is no
  implicit replay path. A replacement worker starts on demand for later
  calls. `lost_detail`, `diagnostics()`, `stderr_tail` and `stdout_tail`
  expose bounded evidence.
- **Late events** for already finalized handles are ignored; duplicate
  terminals and malformed events are protocol errors.

## Worker budgets, lazy pools and queueing

`ExecutionEngine` owns a shared budget for every environment worker across
all generations:

```python
from toolregistry.api import ExecutionEngine

engine = ExecutionEngine(
    max_environment_workers=16,                  # global cap (default 16)
    max_environment_workers_per_environment=None,  # default: equals global
    environment_idle_lease=None,                 # seconds; None disables idle eviction
)
```

- **Lazy startups**: registering a group or tool starts no process. A worker
  is launched only when a call is admitted. Many installed environments cost
  nothing until touched.
- **Per-group pool**: each generation group has `max_workers` (default 1 at
  registration) and optional detached-worker capacity. Local pool creation,
  detached / elastic replacements and broken-worker replacements all reserve
  slots from the shared budget.
- **Global and per-environment capacity** are acquired together. When
  capacity is exhausted, idle or broken unleased workers are evicted first
  (same group, same environment, then other environments when global-limited);
  active calls and usable affinity-bound workers are never evicted.
- **Queueing**: with `queue_timeout=None` or `0`, exhausted capacity rejects
  immediately with `EnvironmentQueueFull`. With a positive `queue_timeout`, the
  call waits up to that deadline (covering capacity contention time) and then
  raises `TimeoutError`. A PTC scope bounds the wait by the remaining scope
  deadline.
- **Idle eviction**: when `environment_idle_lease` (or a group `idle_lease`)
  is set, a group sweeper evicts expired idle, affinity-free pool workers.
  Eviction preserves active calls; affinity workers are preserved while
  usable and invalidated on loss.
- **Removal/shutdown**: removing a generation group (`remove_environment_group`
  or `retire_environment_generation`) marks it removed, aborts stale-epoch
  submissions with `EnvironmentWorkerLost`, and shuts down its workers while
  accounting releases every slot. `engine.shutdown()` releases all pools;
  pools remain lazily reusable.

## Cross-environment Programmatic Tool Calling

PTC orchestration stays host-side: codecell invokes registered tool stubs,
which call back into `registry._invoke_raw()` where authorization, permission,
enable state and logging are enforced. Target tools may live in different
environments, so one PTC program can compose conflicting packages side by
side.

### Execution scope

Each PTC execution establishes a host-side `ExecutionScope` (implementation in
`toolregistry.executor._execution_scope`); every nested call derives a child
scope carrying:

- an immutable root-to-current `ancestry` tuple of execution IDs;
- a monotonic deadline inherited from the parent and bounded by the tool
  timeout / remaining PTC deadline;
- shared cancellation state for the call tree;
- in-flight handle/context accounting and a held-leaf-slot guard;
- retained finished-scope state until host leaves actually finish cleanup
  (`retained_state_count()` is a diagnostic).

PTC orchestration itself holds **no** environment worker slot; only leaf
calls acquire and release worker capacity. Execution IDs, remaining
timeouts and queue deadlines are forwarded to the environment submission.

Failure modes are rejected before enqueue:

- **Recursive PTC**: calling `programmatic_tool_call` inside an active PTC
  scope raises `RecursivePtcError` before any backend enqueue (the tool is
  also excluded from the PTC namespace). Inner code does not run.
- **Nested synchronous wait while holding a required slot**: raises
  `NestedWaitDeadlockError` before the environment callback, so a global
  capacity-one saturation point cannot deadlock. Once the slot is released,
  the call can proceed.
- **Cancelled or expired scope**: rejected before enqueue.
- **Abandoned or timed-out leaf**: remaining host-side handles are cancelled
  and the scope state is retained until the underlying environment request
  reaches terminal cleanup. Nothing is replayed.

### Value boundary

Codecell 0.4.x transports broader tagged Python values and caps one tool value
at 1 MiB. Target environment workers accept only the strict JSON subset inside
their 16 MiB frames. The PTC boundary bridges the two without rewriting:

| Rule | Detail |
|------|--------|
| Arguments | Validated before enqueue against the strict target contract, with `$` paths |
| Results | Validated against the strict target contract and must fit the codecell per-tool-value limit (`1,048,576` bytes) |
| Tagged codecell values | `datetime`, `date`, `time`, `timedelta`, `Decimal`, `UUID`, `Path`, `set`, `frozenset`, `bytes`, `bytearray` are **rejected** for environment tools with `PtcValueError` (`.path`, `.code`) |
| Other invalid values | Cycles, non-finite floats, non-string keys and unsupported objects are rejected, never coerced |
| Oversized results | Rejected before returning to codecell with `code="ptc_result_too_large"` |
| Embedded tools | Keep the codecell value set; tagged values still pass through to embedded tools |
| Host handles | Wrapped as `ScopedEnvironmentHandle` host-side; handles/scope objects never cross into codecell or the target |

Argument rejection codes are `ptc_argument_rejected` and
`ptc_arguments_too_large` (plus `ptc_arguments_invalid` for a non-object);
result codes are `ptc_result_rejected`, `ptc_result_too_large` and
`ptc_result_not_encodable`. These are internal boundary errors surfaced as
`ToolError` inside PTC code.

```python
# Two environments with conflicting `dep` versions compose in one PTC program:
# result = left_version() + "|" + right_version() + "|" + str(left_add(a=2, b=3))
# Only JSON-native values cross the target boundary.
```

## Direct `ExecutionContext` bridging

For non-PTC environment calls, a caller-supplied `ExecutionContext` is bridged
to the host-side `EnvironmentExecutionHandle`:

```python
from toolregistry import ExecutionContext

ctx = ExecutionContext()
ctx._add_progress_listener(lambda report: print(report.message))
result = registry.invoke("summarize", {"query": "climate"}, context=ctx)
# From another thread: ctx.cancel()  (public cooperative cancel, idempotent)
```

- **Progress**: every environment `ProgressReport` (including `chunk`/`result`
  kinds and buffered replay) is forwarded to progress listeners registered on
  the host context.
- **Cancellation**: `ctx.cancel()` (or the existing `ctx._request_cancel()`)
  calls `handle.cancel()`: a cooperative cancel frame followed by bounded
  grace, with unresponsive workers retired as `EnvironmentUnknownOutcome` and
  no replay. A context already cancelled before submission returns a
  cancelled outcome without dispatching to the worker.
- **Deadlines**: `ToolMetadata.timeout` (and the per-call timeout via the
  backend) becomes the worker-owned execution deadline when no separate
  `execution_timeout` is supplied. V5 scope-supplied `timeout`,
  `execution_timeout` and `queue_timeout` are respected as-is.
- **Never forwarded**: the `ExecutionContext` object is never serialized or
  sent to the target worker, and `_ctx` is stripped from environment
  argument dictionaries at every path. A non-`ExecutionContext` value under
  `_ctx` is dropped.
- **Server-style `_ctx` injection**: environment-bound tool callables satisfy
  `should_inject_context(tool.callable) is True`; `Tool.run(parameters,
  ctx=ctx)`, `Tool.arun(...)`, and the callable wrapper's
  `call_sync(..., _ctx=ctx)` / `call_async(..., _ctx=ctx)` take the same
  bridging path. The published schema and parameter list exclude `_ctx`.
- **PTC compatibility**: inside an active PTC scope, direct context bridging
  is not applied (avoiding duplicate progress/cancellation watchers). All
  bridging listeners are unsubscribed when the handle reaches terminal state.
- **Embedded tools**: existing `_ctx` injection for embedded tools is
  unchanged.

## Binding metadata and generation lifecycle hooks

The public binding helpers let a routing layer (such as the Server adapter)
inspect, unbind and retire environment tools without touching private engine
internals or importing target packages.

```python
from toolregistry.environment import (
    EnvironmentToolBinding,
    environment_binding_for_tool,
    remove_environment_group,
    retire_environment_generation,
    unregister_environment_tools,
)

binding = environment_binding_for_tool(tool)   # None for embedded tools
if binding is not None:
    print(binding.tool_id, binding.environment_id, binding.generation_id)

# Unbind dropped/stale tools (disabled tools included; embedded tools untouched):
removed = unregister_environment_tools(
    registry, environment_id="env-analysis", generation_id="gen-old"
)

# After leases for a generation are released, retire its tools and worker group:
retire_environment_generation(
    registry, engine, "env-analysis", "gen-old", wait=True
)
```

| Helper | Behavior |
|--------|----------|
| `EnvironmentToolBinding` | Frozen dataclass: `environment_id`, `generation_id`, `interpreter`, `source_id`, `module`, `qualname`, `tool_id`, `schema`, `diagnostics`, `output_schema`; `to_dict()` returns JSON-friendly copies |
| `environment_binding_for_tool(tool)` | Immutable binding from the attached target and/or `metadata.extra`; safe on namespace/requalified copies; `None` for embedded tools |
| `unregister_environment_tools(registry, *, environment_id=None, generation_id=None, tool_names=None)` | At least one selector required; removes only environment-bound tools including disabled ones (uses `list_tools(include_disabled=True)` with a fallback); returns removed names in registration order; idempotent |
| `remove_environment_group(engine, environment_id, generation_id, *, wait=True)` | Removes one generation's worker group; returns `True` if a group existed, `False` if absent; idempotent |
| `retire_environment_generation(registry, engine, environment_id, generation_id, *, tool_names=None, wait=True)` | Unregisters a generation's tools, then removes its worker group; returns removed names |

A typical adapter maps a committed revision to these helpers: register active
bindings with `register_discovered_tools(..., allow_replace=True)`, unbind
names dropped by the revision, keep old generation groups until leases drain,
then call `retire_environment_generation()` on retired or quarantined
generations. `remove_environment_group()` is idempotent and safe to call on a
generation that was never registered.

## Compatibility notes

- **Embedded and trusted worker paths are unchanged.** Direct IPC
  (`executor/_direct_ipc.py`), resident workers (`_resident_worker.py`) and
  the IPC transport (`_ipc_transport.py`) keep their trusted pickle-based
  paths for existing workers. The environment worker boundary is a separate
  path for untrusted/isolated target interpreters and does not switch the
  global multiprocessing start method or change embedded execution behavior.
- **No semantic adapters.** The managed/target venv provides dependency
  isolation only; argument and return values use strict JSON with explicit
  diagnostics instead of generated adapters for arbitrary Python types.
- **Missing binding preserves embedded routing.** Tools that are not
  environment-bound keep their existing execution, `_ctx` injection and PTC
  value behavior.
- **Contract version.** The worker protocol is version 1
  (`PROTOCOL_VERSION = 1`, `MAX_FRAME_BYTES = 16 * 1024 * 1024`); the
  environment execution contract v1 is documented in
  `design/v0/README.md` of the core repository.

## See Also

- [Environment API Reference](../api/core/environment.md) — exported classes,
  functions and errors
- [Executor Backends](concurrency_modes.md) — backends, `ExecutionContext` and
  timeout behavior
- [Programmatic Tool Calling](programmatic_tool_calling.md) — PTC runtime,
  limits and cross-environment composition
- [Server managed environments](https://toolregistry-server.readthedocs.io/en/latest/guides/environments/) —
  provisioning, durable lifecycle, Admin API and route admission

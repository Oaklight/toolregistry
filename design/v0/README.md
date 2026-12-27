# Environment execution contract v1

Decision for Oaklight/toolregistry#546. Baselines Core v0.23.0 and Server v0.12.0.

## Boundaries found in the existing implementation

* executor/_direct_ipc.py starts a multiprocessing spawn child. _resident_worker.py
  also depends on spawn and loads a cloudpickle snapshot of the tool table.
  _ipc_transport.py uses highest-protocol pickle and loads objects on receipt.
  A compatible protocol number cannot ensure importable classes or safe decoding.
  Retain these paths for existing trusted workers only. Switching the global
  multiprocessing executable would affect unrelated environments.
* Server admin/registration.py::_import_python_target imports in the host.
  Branch before that helper for a bound source, including refresh and recovery.
* runtimes/_ptc_controller.py keeps the code tool in the main process.
  _ptc_tool.py supplies Codecell with callbacks into registry._invoke_raw.
  Keep that authorization and logging boundary. Codecell's own IPC terminates
  at the callback. Never forward its serialized objects to a package worker.

## Ownership and identity

Server persists package_id (installation request and resolved distribution),
environment_id (stable execution location), generation_id (unique immutable
build within that environment), source_id (module, optional qualified path,
selection and environment), and tool_id (stable source plus selected export).
Packages and environments are many-to-many via generation inventories. Default
to one managed venv per request. External environments are operator-owned,
never installed into or collected. Missing binding preserves embedded routing.

Core receives an immutable snapshot of environment_id, generation_id, absolute
interpreter path (preserve venv symlinks), source_id, module, qualname, schema
and tool_id. Resolve and lease atomically at admission. Pin through terminal
cleanup including streams and elastic continuations. A new generation cannot
retarget a queued handle. Recheck access per callback.

## Worker boundary

Launch the selected executable with -I and an absolute, host-supplied stdlib
bootstrap. No SDK in the target. Use dedicated bidirectional pipes or socket,
drain stdout and stderr separately. Four-byte unsigned big-endian length then
UTF-8 JSON object, reject zero and over-limit lengths before allocation
(initial ceiling 16 MiB). Read exactly, reject malformed frames and duplicates.
First hello advertises protocol 1, Python version, prefix, generation and
capabilities. Verify against launch expectations before accepting calls.
Reject mismatches and missing required capabilities with explicit diagnostics.

Use type, request_id and payload. Requests discover, call, cancel, shutdown.
Replies progress and chunk carry monotonic sequence per call, followed by
exactly one result, error or cancelled. Error includes code, message and
optional parameter path. Host owns deadline and sends remaining duration.
On cancellation request cooperative stop, then retire an unresponsive worker
after bounded grace. Fail unfinished handles on EOF or protocol failure,
distinguish unknown outcome after dispatch, never implicitly replay. Replace
on demand. Ignore late events for finalized handles.

Values are null, bool, integer, finite float, string, arrays and string-keyed
objects. Reject cycles, nonfinite values, implicit key coercion and unsupported
objects at the boundary with paths. Handles stay host-side. Stateful instances
require explicit worker affinity and invalidate on loss. Never migrate live
state. Target discovery uses standard distribution inventory and explicit
module selection, inspect signatures and report unsupported arguments,
annotations and defaults before registration. No generated semantic adapters.
A venv provides dependency isolation only.

## Scheduling and lifecycle

ExecutionEngine routes direct and PTC calls identically via ExecutionContext
and ExecutionHandle. Keep embedded local execution and valid in-worker local
calls. Same environment alone does not authorize bypassing registry policy.
PTC orchestration holds no leaf slot. Propagate ancestry, cancellation and
remaining deadline. Reject recursive PTC and any synchronous nested wait
holding a required slot before enqueue. Test with global capacity one.
Acquire global and generation capacity together, start lazily, evict idle
unleased workers, account for elastic replacements and detached processes
against the global budget. Preserve native async and progressive delivery.

Server resolves then stages at the final unique path (venv scripts can embed
absolute paths), installs and probes in target, persists inventory and schemas,
then compare-and-swaps active generation and bindings in one transaction.
Publish snapshots by revision. On failure leave active revision intact.
Rollback republishes a retained validated snapshot. Uninstall stops admission.
Drain old leases and workers before GC. Protect rollback pins and staged builds.
On restart rebuild from committed revision, reconcile process ownership and
leases before cleanup, quarantine uncertain generations and never replay work.

## Probe scope

Run python3 design/v0/probe.py /absolute/path/to/venv/bin/python.
On lambda10 CPython 3.10.12 to a clean 3.12.10 venv and the reverse to system
3.10.12 both returned 42. This only verifies isolated launch and framed JSON
in both directions using stdio. Dedicated channels, hostile frames, async,
fault recovery and scaling require V1 through V8 tests.

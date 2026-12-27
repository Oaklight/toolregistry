# Programmatic Tool Calling (PTC)

PTC lets LLMs write Python code that orchestrates multiple tool calls in a single code block, reducing round-trips and token consumption.

## Quick start

```python
from toolregistry import ToolRegistry

registry = ToolRegistry()
registry.register(search)
registry.register(summarize)
registry.ptc.enable()  # registers "programmatic_tool_call" tool

# Now the LLM can generate tool_use("programmatic_tool_call", {code: "..."})
```

## How it works

```
LLM: tool_use("programmatic_tool_call", {code: "..."})
  → CodeExecutionTool.execute(code)
    → Subprocess: exec(code, {search: stub, summarize: stub})
      → search(query="weather")
        → IPC → main process → registry.invoke("search", {...})
        → result back via IPC
      → summarize(data)
        → IPC → main process → registry.invoke("summarize", {...})
        → result back via IPC
      → print(final_output)
    → return stdout to LLM
```

**Key points:**

- Code runs in an **isolated subprocess** — crashes don't affect the main process
- Tool calls go through `registry._invoke_raw()`, which applies the same permission checks, enable state, and logging as `registry.invoke()`
- Only `print()` output is returned to the LLM — intermediate results stay in variables
- An **advisory AST validator** rejects common dangerous constructs (file I/O, unsafe imports) before execution. A program can get around it, so do not rely on it as a security boundary.

## Example: multi-tool orchestration

Without PTC (3 round-trips):

```
Turn 1: LLM → tool_use("search", {query: "..."})     → result
Turn 2: LLM → tool_use("filter", {data: result, ...}) → filtered
Turn 3: LLM → tool_use("summarize", {data: filtered}) → summary
```

With PTC (1 round-trip):

```python
# LLM generates this code:
data = search(query="climate change")
filtered = [item for item in data if item["year"] >= 2024]
summary = summarize(data=filtered)
print(f"Found {len(filtered)} recent articles.\n{summary}")
```

## Execution model

PTC uses a **two-layer isolation** design:

```
execute_tool_calls() → ThreadBackend (main process)
  → PtcTool.execute(code)
    → IpcSubprocessRuntime (isolated subprocess)
      → exec(code, tool_stubs)
        → tool_stub() → IPC → main process → registry.invoke()
```

- **Outer layer (ThreadBackend)**: PTC always runs in the main process thread, never in `ProcessPoolBackend`. This ensures `registry.invoke()` callbacks operate on the real registry — not a pickled copy. The `force_thread` metadata flag enforces this automatically.
- **Inner layer (IpcSubprocessRuntime)**: LLM-generated code runs in an isolated executor process. A supervisor that owns the protocol channel to the main process starts and manages it. Crashes and runaway code stay inside that process tree. Memory limits are not enforced yet (see [codecell#30](https://github.com/Oaklight/codecell/issues/30)). Tool calls are forwarded back to the main process over bidirectional IPC.

Crash isolation is provided by `IpcSubprocessRuntime`, independently of the executor backend.

## Safety model

| Layer | Protection |
|-------|-----------|
| **Advisory AST validation** | Rejects `import os`, `open()`, `eval()`, `subprocess`, network access, etc. before execution. The check is best effort; a program can bypass it (see codecell's `THREAT_MODEL.md`). |
| **Subprocess isolation** | Code runs in a separate executor process tree owned by a supervisor. Crashes and runaway loops stay contained. CPU and memory limits (rlimits) are not enforced yet. |
| **Permission enforcement** | Tool calls go through `registry._invoke_raw()`, which applies the same permission checks and logging as `registry.invoke()`. |
| **Namespace restriction** | Only registered tools are in scope; registry internals are not reachable. |

## Invocation tracking

Each PTC execution generates a `tr_ptc_` invocation ID shared by all tool calls within that execution:

```python
registry.enable_logging()
registry.ptc.enable()

tool = registry.get_tool("programmatic_tool_call")
tool.run({"code": "print(add(a=1, b=2))"})

# Get the invocation ID
# registry.ptc.last_invocation_id
inv_id = registry.ptc.last_invocation_id  # "tr_ptc_a1b2c3d4"

# Query all tool calls from this execution
log = registry.get_execution_log()
entries = log.get_entries(invocation_id=inv_id)
```

## Errors, limits and timeouts

Inside PTC code a failed tool call raises `ToolError`, a `RuntimeError`
subclass with `.tool`, `.error_type` and `.message`. Catch `RuntimeError`
to continue:

```python
try:
    data = search(query="...")
except RuntimeError as exc:
    print("search failed:", exc)
```

On timeout or failure, `programmatic_tool_call` returns whatever was
printed before it stopped. A timeout message also names the tool call that
was in flight. A tool call abandoned by a timeout can still finish in the
main process and have side effects.

## Configuration

```python
# Overall timeout (default: 30 seconds), including time spent in tool calls
registry.ptc.enable(timeout=60)

# Per-tool timeout: a slow call raises ToolError with
# error_type == "ToolTimeout" and the code continues
registry.ptc.enable(tool_timeout=10)

# Cap tool calls answered in one execution (extra calls raise ToolError
# with error_type == "ToolCallLimit")
registry.ptc.enable(max_tool_calls=20)

# Disable when not needed
registry.ptc.disable()
```

## Tools in target environments

Tools registered through `toolregistry.environment` run in their own target
Python interpreter, and one PTC program can compose tools from different
environments with conflicting packages. Tool calls still go through
`registry._invoke_raw()` in the host, so permissions, enable state and logging
stay host-side, and the target environment needs no SDK.

- **Execution scope**: nested calls propagate ancestry, remaining deadline and
  cancellation. PTC orchestration holds no environment worker slot; leaf calls
  acquire and release worker capacity. Recursive PTC is rejected before enqueue
  (`RecursivePtcError`), and a synchronous nested wait holding a required leaf
  slot is rejected (`NestedWaitDeadlockError`) instead of deadlocking.
- **Strict value boundary**: environment-tool arguments and results must be
  JSON-native. Codecell tagged Python values (`datetime`, `date`, `time`,
  `timedelta`, `Decimal`, `UUID`, `Path`, `set`, `frozenset`, `bytes`,
  `bytearray`), cycles, non-finite floats, non-string keys and unsupported
  objects are **rejected** for environment tools — never silently rewritten —
  and results above codecell's 1 MiB per-value limit are rejected explicitly.
  Embedded tools keep the codecell value set.
- **No replay**: abandoning or timing out a leaf call cancels it with a bounded
  grace and retains the scope state until the environment request reaches
  terminal cleanup; a lost worker reports an unknown outcome and the call is
  never replayed.

See [Managed Target Environments](environments.md) for the full boundary and
error codes.

## Requirements

PTC requires the `codecell` package (0.4.x, at least 0.4.1; `codecell>=0.4.1,<0.5.0`):

```bash
pip install toolregistry[ptc]
```

## What PTC cannot do

- **Call tools not registered in the registry** — only namespace-injected tools are available
- **Persist state between executions** — each `execute()` runs in a fresh subprocess
- **Access files or network directly** — the validator rejects common attempts, but a program can get around it. Use a registered tool for I/O, and run untrusted code only inside an external sandbox.
- **Import arbitrary Python packages** — only [safe computation modules](https://github.com/Oaklight/codecell#validators) are allowed

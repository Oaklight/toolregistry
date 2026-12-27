# Environments

`toolregistry.environment` is the public facade for executing tools in isolated
target Python interpreters. It owns target-side discovery, callable selection,
stable source/tool identities, environment tool registration, the host-side
worker/discovery client prefix and generation-lifecycle binding hooks. The same
new names are also re-exported from `toolregistry.api`.

The host never imports target modules; see
[Managed Target Environments](../../usage/environments.md) for the workflow,
protocol details, PTC value boundary and compatibility notes.

## Public exports

| Export | Kind | Purpose |
|--------|------|---------|
| `EnvironmentWorker` | Class | Host client supervising one target-interpreter bootstrap process |
| `EnvironmentTarget` | Dataclass | Immutable environment-bound tool snapshot |
| `EnvironmentExecutionHandle` | Class | `ExecutionHandle` for one target-environment call |
| `EnvironmentToolBinding` | Dataclass | Immutable public view of an environment-bound tool's binding |
| `discover`, `build_discovery_payload`, `parse_discovery_payload`, `select_tools` | Functions | Target discovery, payload helpers and explicit selection |
| `DiscoveredTool`, `DiscoveryDiagnostic`, `DiscoveryResult`, `DistributionInfo` | Dataclasses | Discovery result models |
| `compute_source_id`, `compute_tool_id` | Functions | Stable `src_` / `tool_` SHA-256 identities |
| `register_discovered_tools` | Function | Register selected callables with `ToolRegistry`/`ExecutionEngine` |
| `environment_binding_for_tool`, `unregister_environment_tools` | Functions | Inspect and unbind environment-bound tools |
| `remove_environment_group`, `retire_environment_generation` | Functions | Remove/retire a generation's worker group and tools |
| `EnvironmentError` and subclasses | Exceptions | Boundary, value, call, worker-loss and capacity errors |
| `DiscoveryError`, `EnvironmentRegistrationError` | Exceptions | Discovery and registration validation errors |

### Constants

| Constant | Value |
|----------|-------|
| `PROTOCOL_VERSION` | `1` |
| `MAX_FRAME_BYTES` | `16 * 1024 * 1024` (16 MiB) |
| `DEFAULT_REQUIRED_CAPABILITIES` | `("call",)` |

### Errors

| Exception | Base | Attributes |
|-----------|------|------------|
| `EnvironmentError` | `RuntimeError` | — |
| `EnvironmentProtocolError` | `EnvironmentError` | `outcome_unknown` |
| `EnvironmentHandshakeError` | `EnvironmentProtocolError` | inherits `outcome_unknown` |
| `EnvironmentValueError` | `EnvironmentError` | `path` (rooted, default `"$"`) |
| `EnvironmentCallError` | `EnvironmentError` | `code`, `message`, `path`, `exception_type` (error codes include `instance_error`, `discovery_error`, `discovery_unavailable`) |
| `EnvironmentWorkerLost` | `EnvironmentError` | — |
| `EnvironmentUnknownOutcome` | `EnvironmentWorkerLost` | dispatched call lost its worker; never replayed |
| `EnvironmentAffinityLost` | `EnvironmentWorkerLost` | affinity binding invalidated by worker loss |
| `EnvironmentQueueFull` | `RuntimeError` | no-wait worker capacity rejection |
| `DiscoveryError` | `ValueError` | `code`, `path`, `diagnostics` |
| `EnvironmentRegistrationError` | `ValueError` | `code`, `path` |

## Worker client

### `EnvironmentWorker`

::: toolregistry.environment.EnvironmentWorker
    options:
        show_source: false

### `EnvironmentTarget`

::: toolregistry.environment.EnvironmentTarget
    options:
        show_source: false

### `EnvironmentExecutionHandle`

::: toolregistry.environment.EnvironmentExecutionHandle
    options:
        show_source: false

## Discovery API

### `discover`

::: toolregistry.environment.discover
    options:
        show_source: false

### `build_discovery_payload`

::: toolregistry.environment.build_discovery_payload
    options:
        show_source: false

### `parse_discovery_payload`

::: toolregistry.environment.parse_discovery_payload
    options:
        show_source: false

### `select_tools`

::: toolregistry.environment.select_tools
    options:
        show_source: false

### Result models

`DiscoveryResult` contains `module`, `qualname`, `tools`, `distributions` and
`diagnostics`, with `errors`, `warnings`, `supported_tools`, `tool(name)` and
`to_dict()`. `DiscoveredTool` carries `name`, `qualname`, `kind`, `resolution`,
`description`, `is_async`, `parameters`, `output_schema` and `diagnostics`, with
`errors`, `warnings`, `supported` and `to_dict()`. `DiscoveryDiagnostic` carries
`code`, `message`, `path`, `severity`, `is_error` and `to_dict()`.
`DistributionInfo` carries `name` and `version`.

Discovery payloads use `module` (required), optional `qualname` and optional
`selection`; diagnostics use `{"code", "message", "path", "severity"}` with
error and warning severities. See
[Discovery and selection](../../usage/environments.md#discovery-and-selection)
for the diagnostic codes and supported annotation set.

## Identity

### `compute_source_id`

::: toolregistry.environment.compute_source_id
    options:
        show_source: false

### `compute_tool_id`

::: toolregistry.environment.compute_tool_id
    options:
        show_source: false

## Registration

### `register_discovered_tools`

::: toolregistry.environment.register_discovered_tools
    options:
        show_source: false

Registered tools expose `metadata.source == "environment"` and the identity,
schema, diagnostics and optional output schema in `metadata.extra`; the bound
callable receives `environment_target` / `environment_submission`, and the
registered `Tool` carries `_environment_target` / `_environment_submission`.

## Binding metadata and lifecycle hooks

### `EnvironmentToolBinding`

::: toolregistry.environment.EnvironmentToolBinding
    options:
        show_source: false

### `environment_binding_for_tool`

::: toolregistry.environment.environment_binding_for_tool
    options:
        show_source: false

### `unregister_environment_tools`

::: toolregistry.environment.unregister_environment_tools
    options:
        show_source: false

### `remove_environment_group`

::: toolregistry.environment.remove_environment_group
    options:
        show_source: false

### `retire_environment_generation`

::: toolregistry.environment.retire_environment_generation
    options:
        show_source: false

## See Also

- [Managed Target Environments](../../usage/environments.md) — usage guide,
  worker protocol, budgets, cross-environment PTC and `ExecutionContext`
  bridging
- [Executor Backends](executor.md) — `ExecutionContext`, `ExecutionHandle` and
  timeout behavior
- [Runtimes (PTC)](runtimes.md) — programmatic tool calling

# 环境

`toolregistry.environment` 是在隔离的目标 Python 解释器中执行工具的公开门面。它负责
目标侧发现、callable 选择、稳定的来源/工具标识、环境工具注册、宿主侧 worker/发现客户端
以及代生命周期绑定钩子。这些新名称也会从 `toolregistry.api` 重新导出。

宿主绝不导入目标模块；工作流程、协议细节、PTC 值边界与兼容性说明见
[托管目标环境](../../usage/environments.md)。

## 公开导出

| 导出 | 类型 | 用途 |
|------|------|------|
| `EnvironmentWorker` | 类 | 监管一个目标解释器引导进程的宿主客户端 |
| `EnvironmentTarget` | dataclass | 不可变的环境绑定工具快照 |
| `EnvironmentExecutionHandle` | 类 | 单次目标环境调用的 `ExecutionHandle` |
| `EnvironmentToolBinding` | dataclass | 环境绑定工具的不可变公开绑定视图 |
| `discover`、`build_discovery_payload`、`parse_discovery_payload`、`select_tools` | 函数 | 目标发现、payload 辅助与显式选择 |
| `DiscoveredTool`、`DiscoveryDiagnostic`、`DiscoveryResult`、`DistributionInfo` | dataclass | 发现结果模型 |
| `compute_source_id`、`compute_tool_id` | 函数 | 稳定的 `src_` / `tool_` SHA-256 标识 |
| `register_discovered_tools` | 函数 | 把选中的 callable 注册到 `ToolRegistry`/`ExecutionEngine` |
| `environment_binding_for_tool`、`unregister_environment_tools` | 函数 | 检查并解绑环境绑定工具 |
| `remove_environment_group`、`retire_environment_generation` | 函数 | 移除/退役代的 worker 组与工具 |
| `EnvironmentError` 及其子类 | 异常 | 边界、值、调用、worker 丢失与容量错误 |
| `DiscoveryError`、`EnvironmentRegistrationError` | 异常 | 发现与注册校验错误 |

### 常量

| 常量 | 值 |
|------|----|
| `PROTOCOL_VERSION` | `1` |
| `MAX_FRAME_BYTES` | `16 * 1024 * 1024`（16 MiB） |
| `DEFAULT_REQUIRED_CAPABILITIES` | `("call",)` |

### 异常

| 异常 | 基类 | 属性 |
|------|------|------|
| `EnvironmentError` | `RuntimeError` | — |
| `EnvironmentProtocolError` | `EnvironmentError` | `outcome_unknown` |
| `EnvironmentHandshakeError` | `EnvironmentProtocolError` | 继承 `outcome_unknown` |
| `EnvironmentValueError` | `EnvironmentError` | `path`（带根路径，默认 `"$"`） |
| `EnvironmentCallError` | `EnvironmentError` | `code`、`message`、`path`、`exception_type`（错误码包含 `instance_error`、`discovery_error`、`discovery_unavailable`） |
| `EnvironmentWorkerLost` | `EnvironmentError` | — |
| `EnvironmentUnknownOutcome` | `EnvironmentWorkerLost` | 已派发调用丢失 worker；绝不重放 |
| `EnvironmentAffinityLost` | `EnvironmentWorkerLost` | affinity 绑定因 worker 丢失而失效 |
| `EnvironmentQueueFull` | `RuntimeError` | 非等待式 worker 容量拒绝 |
| `DiscoveryError` | `ValueError` | `code`、`path`、`diagnostics` |
| `EnvironmentRegistrationError` | `ValueError` | `code`、`path` |

## Worker 客户端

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

## 发现 API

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

### 结果模型

`DiscoveryResult` 包含 `module`、`qualname`、`tools`、`distributions` 与
`diagnostics`，并提供 `errors`、`warnings`、`supported_tools`、`tool(name)` 与
`to_dict()`。`DiscoveredTool` 携带 `name`、`qualname`、`kind`、`resolution`、
`description`、`is_async`、`parameters`、`output_schema` 与 `diagnostics`，并提供
`errors`、`warnings`、`supported` 与 `to_dict()`。`DiscoveryDiagnostic` 携带
`code`、`message`、`path`、`severity`、`is_error` 与 `to_dict()`。
`DistributionInfo` 携带 `name` 与 `version`。

发现 payload 使用 `module`（必需）、可选 `qualname` 与可选 `selection`；诊断使用
`{"code", "message", "path", "severity"}`，级别为 error 与 warning。诊断码与支持的
注解集合见[发现与选择](../../usage/environments.md#发现与选择)。

## 标识

### `compute_source_id`

::: toolregistry.environment.compute_source_id
    options:
        show_source: false

### `compute_tool_id`

::: toolregistry.environment.compute_tool_id
    options:
        show_source: false

## 注册

### `register_discovered_tools`

::: toolregistry.environment.register_discovered_tools
    options:
        show_source: false

已注册工具暴露 `metadata.source == "environment"`，并在 `metadata.extra` 中携带标识、
schema、诊断与可选输出 schema；绑定的 callable 接收 `environment_target` /
`environment_submission`，已注册的 `Tool` 携带 `_environment_target` /
`_environment_submission`。

## 绑定元数据与生命周期钩子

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

## 另见

- [托管目标环境](../../usage/environments.md) —— 使用指南、worker 协议、预算、
  跨环境 PTC 与 `ExecutionContext` 桥接
- [Executor 后端](executor.md) —— `ExecutionContext`、`ExecutionHandle` 与超时行为
- [运行时 (PTC)](runtimes.md) —— 程序化工具调用

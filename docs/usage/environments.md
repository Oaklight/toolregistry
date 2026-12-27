# 托管目标环境

ToolRegistry 可以在**独立隔离的 Python 解释器**中执行工具，同时把注册、schema
生成、权限、日志与程序化工具调用（PTC）保留在宿主进程中。目标环境是普通的虚拟
环境：其中安装的包无需 ToolRegistry 或任何 SDK，其模块也绝不会被导入宿主进程。

本页介绍公开的 `toolregistry.environment` API、worker 边界与协议语义、worker 预算与
连接池、跨环境 PTC，以及直接 `ExecutionContext` 桥接。托管虚拟环境的置备与持久生命
周期（`EnvironmentStore`、`EnvironmentProvisioner`、`EnvironmentLifecycle`、管理
API 与 **环境** 标签页）位于
[`toolregistry-server`](https://toolregistry-server.readthedocs.io/zh-cn/latest/guides/environments/)。

## 整体结构

```
ToolRegistry / ExecutionEngine（宿主进程）
    ├── register_discovered_tools(...)      # 绑定准入的 Tool 对象
    ├── ExecutionContext 桥接               # 进度 / 取消 / 截止时间
    └── 环境 worker 组                       # 每个 (environment, generation) 一组
            │  固定到 environment_id + generation_id + 解释器路径
            ▼
   <target interpreter> -I <绝对路径的纯标准库引导脚本> --fd N --generation G
            └── 通过专用通道传输严格 JSON 帧式 IPC
```

- 宿主**绝不导入**目标模块。发现、schema 生成与调用都在目标解释器中运行。
- 目标无需 ToolRegistry 包，也无需 SDK：引导脚本仅依赖标准库，通过 `-I`（隔离模式）
  以绝对路径加载。
- 每个工具都携带不可变的 [`EnvironmentTarget`](../api/core/environment.md) 快照：
  `environment_id`、`generation_id`、绝对路径 `interpreter`（保留 venv 符号链接）、
  `source_id`、`module`、`qualname`、`schema` 与 `tool_id`。
- 环境契约为版本 1（见核心仓库 `design/v0/README.md` 中的 V0 契约）。

## 安装与前置条件

环境集成属于 `toolregistry` 本身；宿主与目标都不需要额外 extra。

- 宿主需要目标解释器的绝对路径。绝不要解析 venv 符号链接：venv 脚本与目录布局内嵌
  了符号链接前缀。
- 目标解释器必须能以 `-I` 运行。引导脚本只需要它的标准库。
- 目标 callable 是普通的 Python 函数、静态方法、类方法或实例方法。参数 schema 只为
  JSON 原生注解生成；不支持的签名会在注册前以诊断形式报告（不会生成语义适配器）。

## 发现并注册工具

宿主通过 `EnvironmentWorker` 与目标解释器交互，并借助 `discover()` /
`select_tools()` / `register_discovered_tools()` 从模块名走到已注册工具。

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
interpreter = "/opt/envs/analysis/venv/bin/python"  # 绝对路径，保留符号链接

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

`EnvironmentWorker` 是上下文管理器：进入时调用 `start()`，启动目标引导脚本，按启动
期望（`expected_prefix`、`expected_python_version`、`generation_id`、协议版本与
声明的能力）校验第一帧 `hello` 并返回 worker；退出时调用 `close(wait=True)` 并始终
清理。握手不匹配会抛出 `EnvironmentHandshakeError`。

| `EnvironmentWorker` 成员 | 作用 |
|--------------------------|------|
| `start()` / `close(wait=True)` | 启动并校验 worker，或关闭它（幂等） |
| `discover(payload, *, timeout=None)` | 原样转发发现 payload 并返回目标回复 |
| `call(module, qualname, arguments, *, tool_id=None, source_id=None, execution_id=None, timeout=None, queue_timeout=None, execution_timeout=None)` | 提交一次调用；返回 `EnvironmentExecutionHandle` |
| `hello`、`started`、`alive`、`is_usable()` | worker 状态 |
| `lost_detail`、`diagnostics()`、`stderr_tail`、`stdout_tail` | worker 丢失诊断与有界输出尾部 |

worker 接受以下构造参数：`bootstrap_path`、`expected_prefix`、
`expected_python_version`、`required_capabilities`（默认 `("call",)`）、
`handshake_timeout`（10 秒）、`cancel_grace`（1 秒）、`shutdown_grace`（1 秒）与
`max_frame_bytes`（`MAX_FRAME_BYTES`，16 MiB）。

### 发现与选择

发现使用严格 payload：`module`（必需）、可选 `qualname` 与可选 `selection`（相对于
被检查目标的显式 callable 名称）。`discover(client, module, qualname=...,
selection=...)` 用 `build_discovery_payload()` 构造 payload，向 worker 请求，再用
`parse_discovery_payload()` 校验回复。原始 payload 路径等价：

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

发现只在目标解释器中运行，绝不在宿主中运行。它只做检查——不执行 callable，也不实例化
类。返回内容包括：

- 模块顶层包的标准发行版清单；
- 模块文件；
- 模块中定义的公开函数；
- 所选类的静态/类/实例方法；
- 可调用实例或显式函数 qualname。

`select_tools(result, selected=...)` 接受 `None` 表示选中所有已发现 callable，或
显式名称列表。每个被选中的 callable 都必须受支持；重复、未知或不支持的选中项会抛出
带 `.code`、`.path` 与 `.diagnostics` 的 `DiscoveryError`。

每个 callable 描述符是 `DiscoveredTool`，包含 `name`、`qualname`、`kind`
（`function`、`method`、`staticmethod`、`classmethod`、`callable`）、
`resolution`（`attribute` 或 `instance_method`）、`description`、`is_async`、
`parameters`（JSON Schema）、可选 `output_schema` 以及结构化诊断。实例方法以
`Class.method` 解析：目标 worker 为每个 worker 进程惰性构造并缓存一个所属类实例，
并绑定 `self`；该缓存在 worker 丢失时失效，在引擎提交上显式传入 `affinity=` 可让
有状态调用固定在同一 worker 上。

支持的注解仅限 JSON 原生类型：基本类型（`bool`、`int`、`float`、`str`）、
`list`/`Sequence`、`dict[str, T]`/`Mapping[str, T]`、`Literal`、`TypedDict`、
`Annotated` 约束/描述、`NewType`、类型别名/`Final`、联合/`Optional` 与 `Any`。
名为 `_ctx` 的参数会从生成的 schema 中排除（与嵌入式工具一致），由 worker 注入以
支持协作式取消与进度。

发现诊断使用 `{"code", "message", "path", "severity"}`，`path` 是路径段列表，
`severity` 为 `"error"` 或 `"warning"`。error 级别诊断会阻止该 callable 注册；
warning 仅供参考。

| 诊断码 | 含义 |
|--------|------|
| `invalid_payload` | 发现请求格式错误 |
| `import_error` | 目标模块无法导入 |
| `unknown_qualname`、`unknown_selection` | 未知属性或选择名称 |
| `no_public_callables` | 未找到可调用对象 |
| `unsupported_parameter_kind` | 仅位置参数、`*args` 或 `**kwargs` 参数 |
| `unsupported_signature` | 无法描述签名 |
| `unsupported_annotation`、`unresolved_annotation` | 非 JSON 原生或无法解析的注解 |
| `unsupported_default` | 默认值不是 JSON 原生值（对象、非有限数、元组、循环） |
| `unsupported_callable` | 无法构造的类或不支持的 callable |
| `missing_annotation`（警告） | 参数没有注解 |
| `unsupported_return_annotation`（警告） | 无法推导返回注解 |

### 标识：`compute_source_id` 与 `compute_tool_id`

Core 与 Server 使用同一套基于规范 JSON 编码（SHA-256）的稳定标识：

- `compute_source_id(environment_id=..., module=..., qualname=..., selection=...)`
  返回 `src_<hex>`。选择顺序与重复项不影响结果；`None` 与空/重复列表会被规范化。
- `compute_tool_id(source_id, export)` 为单个选中的导出（例如 `"summarize"` 或
  `"Tools.run"`）返回 `tool_<hex>`。

### `register_discovered_tools`

`register_discovered_tools(registry, engine, tools, *, environment_id,
generation_id, interpreter, module, qualname=None, selection=None,
source_id=None, namespace=None, allow_replace=False, max_workers=1,
expected_prefix=None, expected_python_version=None,
required_capabilities=("call",))` 校验绑定输入，在引擎上注册 worker 组，再为每个
描述符注册一个 `Tool`。

- `interpreter` 必须是绝对路径。
- 省略 `source_id` 时会用 `selection` 或已选工具名计算。
- 每个工具的 `metadata.source == "environment"`，`metadata.source_detail` 描述
  来源/环境/代，`metadata.extra` 包含 `environment_id`、`generation_id`、
  `interpreter`、`source_id`、`module`、`qualname`、`tool_id`、规范化 `schema`
  的深拷贝、`diagnostics` 以及可选 `output_schema`。
- 输入校验失败抛出带 `.code` 与 `.path` 的 `EnvironmentRegistrationError`。

### `EnvironmentTarget`

`EnvironmentTarget` 是不可变的单工具快照：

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

`interpreter` 必须是绝对路径且永不解析（保留 venv 符号链接）。`schema` 会按严格
JSON 校验并深拷贝。调用固定到该目标的 `(environment_id, generation_id)` 组及其
解释器快照；缺失组或解释器快照不匹配会被拒绝，而不是重定向。

### `EnvironmentExecutionHandle`

`EnvironmentExecutionHandle` 实现 `ExecutionHandle` 协议：`execution_id`、
`cancel()`、`status()`、`result(timeout=None)`、`result_async(timeout=None)` 与
`on_progress(callback)`。worker 的进度与 chunk 回复以 `ProgressReport` 对象（fraction、
message、detail、kind）发出；`on_progress` 返回取消订阅回调。worker 报告失败会抛出
`EnvironmentCallError`；worker 丢失在派发前抛出 `EnvironmentWorkerLost`，在派发后
抛出 `EnvironmentUnknownOutcome`（绝不重放）。终态之后的迟到事件会被忽略。

### 异常

除 `EnvironmentQueueFull` 外，所有环境边界异常都继承自 `EnvironmentError`：

| 异常 | 属性 | 触发场景 |
|------|------|----------|
| `EnvironmentProtocolError` | `.outcome_unknown` | 畸形、超限、重复、非单调、重复终态或未知 id 的帧/协议失败 |
| `EnvironmentHandshakeError` | 继承协议异常 | `hello` 不符合启动期望或必需能力 |
| `EnvironmentValueError` | `.path` | 值违反严格 JSON 边界契约 |
| `EnvironmentCallError` | `.code`、`.message`、`.path`、`.exception_type` | 结构化目标错误；也用于 `instance_error`、`discovery_error`、`discovery_unavailable` |
| `EnvironmentWorkerLost` | — | 在产生结果前 worker 丢失 |
| `EnvironmentUnknownOutcome` | 继承 `EnvironmentWorkerLost` | 派发后 worker 丢失；副作用未知（绝不重放） |
| `EnvironmentAffinityLost` | 继承 `EnvironmentWorkerLost` | 有状态 affinity 绑定因 worker 丢失而失效 |
| `EnvironmentQueueFull` | — | 非等待式 worker 预算准入耗尽 |

## Worker 边界与协议

### 启动与分帧

宿主显式启动目标解释器：

```
<interpreter> -I <引导脚本的绝对路径> --fd <套接字 fd> --generation <generation_id>
```

- `-I` 以隔离模式运行 Python，用户 site-packages 与 `PYTHONPATH` 不会泄漏到目标；
  目标中也没有安装 SDK。
- 引导脚本按绝对路径加载，且只在宿主侧导入 ToolRegistry 类型
  （`if __name__ != "__main__"`）。
- 通信使用专用双向通道（socketpair）；stdout 与 stderr 分别排空到有界尾部用于诊断。
- 每帧是 4 字节无符号大端长度，后接 UTF-8 JSON 对象。零长度与超过
  `MAX_FRAME_BYTES`（16 MiB）的长度会在分配前被拒绝。读取严格按长度进行；畸形帧、
  重复键、非对象、非有限数与非法信封都会被拒绝。

### 握手

目标发来的第一帧是 `hello`，`request_id` 为 `None`：

```json
{
  "protocol": 1,
  "python_version": "3.12.10",
  "prefix": "/opt/envs/analysis/venv",
  "generation": "gen-2026-12-26",
  "capabilities": ["call", "cancel", "discover"]
}
```

宿主在接受任何调用前校验协议版本（`PROTOCOL_VERSION = 1`）、Python 版本、prefix、
generation 与必需能力。不匹配会以 `EnvironmentHandshakeError` 和明确诊断失败。
`DEFAULT_REQUIRED_CAPABILITIES` 为 `("call",)`；发现需要 `("call", "discover")`。

### 信封与消息类型

每帧都是 `{"type": str, "request_id": str | null, "payload": object}`。只有
`hello` 的 `request_id` 为 `null`；其余帧都携带非空字符串。

| 方向 | `type` | 含义 |
|------|--------|------|
| 宿主 → 目标 | `discover` | 把严格 JSON 发现 payload 转发给目标发现模块 |
| 宿主 → 目标 | `call` | 用严格 JSON `arguments` 调用 `module` / 可选 `qualname` |
| 宿主 → 目标 | `cancel` | 请求协作式取消一次调用 |
| 宿主 → 目标 | `shutdown` | 停止 worker |
| 目标 → 宿主 | `progress` | 进度更新；携带 `sequence` |
| 目标 → 宿主 | `chunk` | 增量 chunk 更新；携带 `sequence` |
| 目标 → 宿主 | `result` | 恰好一个终态成功回复 |
| 目标 → 宿主 | `error` | 恰好一个终态错误回复：`code`、`message`、可选 `path` 与 `exception_type` |
| 目标 → 宿主 | `cancelled` | 恰好一个终态取消回复 |

一次调用中，`progress` 与 `chunk` 回复携带严格递增的整数 `sequence`，之后恰好是
一个终态 `result`、`error` 或 `cancelled`。出现第二个终态、未知 id 或非单调
sequence 都视为协议违规。

### 值：仅严格 JSON

目标边界只接受 JSON 原生值：`null`、布尔、整数、有限浮点数、字符串、数组（元组规范化
为数组）与字符串键对象。循环引用、非有限浮点数、隐式键转换与不支持的对象都会以带根
路径（`$`、`$.field`、`$[0].key`）被拒绝，任何值都不会跨越边界。

句柄（`EnvironmentExecutionHandle`）保留在宿主侧，绝不发送给 worker。活动状态绝不
迁移：有状态调用在引擎提交上使用显式 `affinity=`，worker 丢失会使该 affinity 失效
（`EnvironmentAffinityLost`）。

### 截止时间、进度、取消与 worker 丢失

- **截止时间由宿主掌控。** 宿主随调用发送剩余时长；`queue_timeout` 限制等待 worker
  容量，`timeout`/`execution_timeout` 限制调用本身。经 `ExecutionEngine` 提交时，未单独
  提供 `execution_timeout` 的单次调用 `timeout` 也会用作 worker 侧执行截止时间；PTC
  作用域可能提供更早的剩余截止时间。
- **进度**以有序的 `progress`/`chunk` 回复到达，通过句柄的 `on_progress` 或桥接的
  `ExecutionContext` 以 `ProgressReport` 暴露。目标函数无需导入 ToolRegistry 即可
  接受注入的 `_ctx` 参数（`_ctx.cancelled`、`_ctx.check_cancelled()`、
  `_ctx.report_progress(...)`、`_ctx.report_result(...)`）。
- **取消**会发送协作式 `cancel` 请求并等待有界 `cancel_grace`。无响应的 worker 会在
  宽限期后被退役；已派发的调用随后报告 `EnvironmentUnknownOutcome`，且**绝不重放**。
- **worker 丢失 / 协议失败**（EOF 或分帧失败）会使所有未完成句柄失败，并区分派发前
  丢失（`EnvironmentWorkerLost`）与派发后丢失（`EnvironmentUnknownOutcome`，
  `.outcome_unknown = True`）。不存在隐式重放路径。后续调用按需启动替代 worker。
  `lost_detail`、`diagnostics()`、`stderr_tail` 与 `stdout_tail` 提供有界证据。
- **迟到事件**对已终结句柄会被忽略；重复终态与畸形事件属于协议错误。

## Worker 预算、惰性连接池与排队

`ExecutionEngine` 为所有代的环境 worker 维护一份共享预算：

```python
from toolregistry.api import ExecutionEngine

engine = ExecutionEngine(
    max_environment_workers=16,                  # 全局上限（默认 16）
    max_environment_workers_per_environment=None,  # 默认：等于全局上限
    environment_idle_lease=None,                 # 秒；None 禁用空闲驱逐
)
```

- **惰性启动**：注册组或工具不会启动任何进程。只有调用获准后才启动 worker。大量已安装
  环境在被触及前不产生开销。
- **每组连接池**：每个代组有 `max_workers`（注册默认 1）与可选 detached worker 容量。
  本地池创建、detached / 弹性替换与损坏 worker 替换都要从共享预算预留槽位。
- **全局与每环境容量**同时获取。容量耗尽时先驱逐空闲或损坏且未租用的 worker（同组、
  同环境，全局受限时再考虑其他环境）；活动调用与可用的 affinity 绑定 worker 永不驱逐。
- **排队**：`queue_timeout=None` 或 `0` 时，容量耗尽立即以 `EnvironmentQueueFull`
  拒绝。正的 `queue_timeout` 会等待至该截止时间（覆盖容量争用时间），超时抛出
  `TimeoutError`。PTC 作用域会用剩余作用域截止时间限制等待。
- **空闲驱逐**：设置 `environment_idle_lease`（或组 `idle_lease`）后，组清理器驱逐
  过期的空闲且无 affinity 的连接池 worker。驱逐保留活动调用；affinity worker 在可用
  时保留，丢失时失效。
- **移除/关闭**：移除代组（`remove_environment_group` 或
  `retire_environment_generation`）会把组标记为已移除，用 `EnvironmentWorkerLost`
  中止陈旧 epoch 的提交，并关闭其 worker、释放所有记账槽位。`engine.shutdown()`
  释放所有连接池；连接池之后仍可惰性复用。

## 跨环境程序化工具调用

PTC 编排保持在宿主侧：codecell 调用注册的工具桩，工具桩回调
`registry._invoke_raw()`，其中执行授权、权限、启用状态与日志记录。目标工具可以位于
不同环境，因此一个 PTC 程序可以并排组合互相冲突的包。

### 执行作用域

每次 PTC 执行都会建立宿主侧的 `ExecutionScope`（实现位于
`toolregistry.executor._execution_scope`）；每个嵌套调用派生一个子作用域，携带：

- 从根到当前执行 ID 的不可变 `ancestry` 元组；
- 从父级继承并被工具超时 / 剩余 PTC 截止时间约束的单调截止时间；
- 调用树共享的取消状态；
- 在途句柄/上下文记账与已持有叶槽位守卫；
- 已结束但宿主叶调用仍在清理时保留的状态（`retained_state_count()` 用于诊断）。

PTC 编排本身**不持有**环境 worker 槽位；只有叶调用会获取和释放 worker 容量。执行 ID、
剩余超时与排队截止时间会转发给环境提交。

以下失败模式会在入队前被拒绝：

- **递归 PTC**：在活动 PTC 作用域内调用 `programmatic_tool_call` 会在任何后端入队前
  抛出 `RecursivePtcError`（该工具也被排除在 PTC 命名空间之外）。内部代码不会运行。
- **持有必需槽位时同步嵌套等待**：会在环境回调前抛出 `NestedWaitDeadlockError`，
  因此全局容量为 1 的饱和点不会死锁。槽位释放后调用可以继续。
- **已取消或过期的作用域**：在入队前拒绝。
- **被放弃或超时的叶调用**：剩余宿主侧句柄会被取消，作用域状态会保留到实际环境请求
  进入终态清理。绝不重放。

### 值边界

codecell 0.4.x 传输范围更广的带标签 Python 值，并将单个工具值限制在 1 MiB。目标环境
worker 在其 16 MiB 帧内只接受严格 JSON 子集。PTC 边界在不改写值的前提下桥接两者：

| 规则 | 细节 |
|------|------|
| 参数 | 入队前按严格目标契约校验，带 `$` 路径 |
| 结果 | 按严格目标契约校验，且必须满足 codecell 单工具值上限（`1,048,576` 字节） |
| codecell 带标签值 | `datetime`、`date`、`time`、`timedelta`、`Decimal`、`UUID`、`Path`、`set`、`frozenset`、`bytes`、`bytearray` 对目标工具**一律拒绝**，抛出 `PtcValueError`（`.path`、`.code`） |
| 其他非法值 | 循环引用、非有限浮点数、非字符串键与不支持对象都会被拒绝，绝不转换 |
| 超大结果 | 返回 codecell 前以 `code="ptc_result_too_large"` 拒绝 |
| 嵌入式工具 | 保留 codecell 值集合；带标签值仍可传给嵌入式工具 |
| 宿主句柄 | 在宿主侧包装为 `ScopedEnvironmentHandle`；句柄/作用域对象绝不进入 codecell 或目标 |

参数拒绝码为 `ptc_argument_rejected`、`ptc_arguments_too_large`（非对象时为
`ptc_arguments_invalid`）；结果拒绝码为 `ptc_result_rejected`、
`ptc_result_too_large` 与 `ptc_result_not_encodable`。这些是内部边界错误，在 PTC
代码中表现为 `ToolError`。

```python
# 两个带有冲突 `dep` 版本的环境可以在一个 PTC 程序中组合：
# result = left_version() + "|" + right_version() + "|" + str(left_add(a=2, b=3))
# 只有 JSON 原生值可以跨越目标边界。
```

## 直接 `ExecutionContext` 桥接

对于非 PTC 的环境调用，调用方传入的 `ExecutionContext` 会桥接到宿主侧的
`EnvironmentExecutionHandle`：

```python
from toolregistry import ExecutionContext

ctx = ExecutionContext()
ctx._add_progress_listener(lambda report: print(report.message))
result = registry.invoke("summarize", {"query": "climate"}, context=ctx)
# 从其他线程：ctx.cancel()  （公开的协作式取消，幂等）
```

- **进度**：每个环境 `ProgressReport`（包括 `chunk`/`result` 种类与已缓冲进度重放）
  都会转发到宿主上下文注册的进度监听器。
- **取消**：`ctx.cancel()`（或已有的 `ctx._request_cancel()`）调用
  `handle.cancel()`：发送协作式取消帧并有界等待宽限，无响应 worker 以
  `EnvironmentUnknownOutcome` 退役且不重放。提交前已取消的上下文会返回取消结果，
  不会向 worker 派发。
- **截止时间**：未单独提供 `execution_timeout` 时，`ToolMetadata.timeout`（以及后端
  传入的单次调用超时）会成为 worker 侧执行截止时间。V5 作用域提供的 `timeout`、
  `execution_timeout` 与 `queue_timeout` 原样生效。
- **绝不转发**：`ExecutionContext` 对象绝不会被序列化或发送到目标 worker，且所有路径
  都会从环境参数字典中剥离 `_ctx`。`_ctx` 下非 `ExecutionContext` 的值会被丢弃。
- **服务端风格 `_ctx` 注入**：环境绑定工具 callable 满足
  `should_inject_context(tool.callable) is True`；`Tool.run(parameters, ctx=ctx)`、
  `Tool.arun(...)` 以及 callable 包装器的 `call_sync(..., _ctx=ctx)` /
  `call_async(..., _ctx=ctx)` 走同一桥接路径。发布的 schema 与参数列表不包含 `_ctx`。
- **PTC 兼容性**：在活动 PTC 作用域内不应用直接上下文桥接（避免重复的进度/取消监听）。
  句柄进入终态时所有桥接监听器都会取消订阅。
- **嵌入式工具**：嵌入式工具现有的 `_ctx` 注入保持不变。

## 绑定元数据与代生命周期钩子

公开的绑定辅助函数让路由层（例如 Server 适配器）无需触碰私有引擎内部，也无需导入目标
包，即可检查、解绑与退役环境工具。

```python
from toolregistry.environment import (
    EnvironmentToolBinding,
    environment_binding_for_tool,
    remove_environment_group,
    retire_environment_generation,
    unregister_environment_tools,
)

binding = environment_binding_for_tool(tool)   # 嵌入式工具返回 None
if binding is not None:
    print(binding.tool_id, binding.environment_id, binding.generation_id)

# 解绑已移除/陈旧的工具（包含已禁用工具；不触碰嵌入式工具）：
removed = unregister_environment_tools(
    registry, environment_id="env-analysis", generation_id="gen-old"
)

# 在某代的租约释放后，退役其工具与 worker 组：
retire_environment_generation(
    registry, engine, "env-analysis", "gen-old", wait=True
)
```

| 辅助项 | 行为 |
|--------|------|
| `EnvironmentToolBinding` | 冻结 dataclass：`environment_id`、`generation_id`、`interpreter`、`source_id`、`module`、`qualname`、`tool_id`、`schema`、`diagnostics`、`output_schema`；`to_dict()` 返回 JSON 友好副本 |
| `environment_binding_for_tool(tool)` | 从挂载的目标和/或 `metadata.extra` 读取不可变绑定；对命名空间/重命名副本安全；嵌入式工具返回 `None` |
| `unregister_environment_tools(registry, *, environment_id=None, generation_id=None, tool_names=None)` | 至少提供一个选择器；只移除环境绑定工具（包括已禁用工具，使用 `list_tools(include_disabled=True)` 并带回退）；按注册顺序返回已移除名称；幂等 |
| `remove_environment_group(engine, environment_id, generation_id, *, wait=True)` | 移除一个代的 worker 组；存在时返回 `True`，不存在返回 `False`；幂等 |
| `retire_environment_generation(registry, engine, environment_id, generation_id, *, tool_names=None, wait=True)` | 先注销该代的工具，再移除其 worker 组；返回已移除名称 |

典型适配器会把已提交的修订映射到这些辅助函数：用
`register_discovered_tools(..., allow_replace=True)` 注册活动绑定，解绑修订中被移除的
名称，在租约排空之前保留旧代组，然后在代进入 retired 或 quarantined 时调用
`retire_environment_generation()`。`remove_environment_group()` 是幂等的，即使该代
从未注册过也可安全调用。

## 兼容性说明

- **嵌入式与受信任 worker 路径保持不变。** 直接 IPC（`executor/_direct_ipc.py`）、
  常驻 worker（`_resident_worker.py`）与 IPC 传输（`_ipc_transport.py`）为现有 worker
  保留受信任的 pickle 路径。环境 worker 边界是面向不受信任/隔离目标解释器的独立路径，
  不会切换全局 multiprocessing 启动方式，也不改变嵌入式执行行为。
- **无语义适配器。** 托管/目标 venv 只提供依赖隔离；参数与返回值使用严格 JSON 与明确
  诊断，而不是为任意 Python 类型生成适配器。
- **缺失绑定保留嵌入式路由。** 非环境绑定的工具保持现有执行、`_ctx` 注入与 PTC 值
  行为。
- **契约版本。** worker 协议为版本 1（`PROTOCOL_VERSION = 1`、
  `MAX_FRAME_BYTES = 16 * 1024 * 1024`）；环境执行契约 v1 记录在核心仓库的
  `design/v0/README.md`。

## 另见

- [环境 API 参考](../api/core/environment.md) —— 导出的类、函数与异常
- [执行后端](concurrency_modes.md) —— 后端、`ExecutionContext` 与超时行为
- [程序化工具调用](programmatic_tool_calling.md) —— PTC 运行时、限制与跨环境组合
- [Server 托管环境](https://toolregistry-server.readthedocs.io/zh-cn/latest/guides/environments/) ——
  置备、持久生命周期、管理 API 与路由准入

# 程序化工具调用 (PTC)

PTC 让 LLM 编写 Python 代码，在一个代码块中编排多个工具调用，减少往返次数和 token 消耗。

## 快速开始

```python
from toolregistry import ToolRegistry

registry = ToolRegistry()
registry.register(search)
registry.register(summarize)
registry.ptc.enable()  # 注册 "programmatic_tool_call" 工具

# LLM 现在可以生成 tool_use("programmatic_tool_call", {code: "..."})
```

## 工作原理

```
LLM: tool_use("programmatic_tool_call", {code: "..."})
  → CodeExecutionTool.execute(code)
    → 子进程: exec(code, {search: stub, summarize: stub})
      → search(query="weather")
        → IPC → 主进程 → registry.invoke("search", {...})
        → 结果通过 IPC 返回
      → summarize(data)
        → IPC → 主进程 → registry.invoke("summarize", {...})
        → 结果通过 IPC 返回
      → print(final_output)
    → 返回 stdout 给 LLM
```

**关键点：**

- 代码在**隔离子进程**中运行——崩溃不会影响主进程
- 工具调用通过 `registry._invoke_raw()` 执行，权限检查、启用状态检查和日志与 `registry.invoke()` 相同
- 只有 `print()` 输出返回给 LLM——中间结果保留在变量中
- **建议性 AST 验证**在运行前拒绝常见危险写法（文件 I/O、不安全的导入）。程序可以绕过它，所以不能把它当作安全边界。

## 示例：多工具编排

不使用 PTC（3 次往返）：

```
Turn 1: LLM → tool_use("search", {query: "..."})     → result
Turn 2: LLM → tool_use("filter", {data: result, ...}) → filtered
Turn 3: LLM → tool_use("summarize", {data: filtered}) → summary
```

使用 PTC（1 次往返）：

```python
# LLM 生成此代码：
data = search(query="climate change")
filtered = [item for item in data if item["year"] >= 2024]
summary = summarize(data=filtered)
print(f"找到 {len(filtered)} 篇近期文章。\n{summary}")
```

## 执行模型

PTC 采用**双层隔离**设计：

```
execute_tool_calls() → ThreadBackend（主进程）
  → PtcTool.execute(code)
    → IpcSubprocessRuntime（隔离子进程）
      → exec(code, tool_stubs)
        → tool_stub() → IPC → 主进程 → registry.invoke()
```

- **外层（ThreadBackend）**：PTC 始终在主进程线程中运行，不使用 `ProcessPoolBackend`。这确保 `registry.invoke()` 回调操作的是真实的 registry，而非 pickle 后的副本。`force_thread` 元数据标志自动强制执行此行为。
- **内层（IpcSubprocessRuntime）**：LLM 生成的代码在隔离的执行器进程中运行，由持有与主进程协议通道的 supervisor 启动和管理。崩溃和失控代码被限制在该进程树内。内存限制尚未实施（见 [codecell#30](https://github.com/Oaklight/codecell/issues/30)）。工具调用通过双向 IPC 转发回主进程。

崩溃隔离由 `IpcSubprocessRuntime` 提供，与 executor backend 无关。

## 安全模型

| 层级 | 保护 |
|------|------|
| **建议性 AST 验证** | 在运行前拒绝 `import os`、`open()`、`eval()`、`subprocess`、网络访问等。这只是尽力而为的检查，程序可以绕过（见 codecell 的 `THREAT_MODEL.md`）。 |
| **子进程隔离** | 代码在由 supervisor 管理的独立执行器进程树中运行，崩溃和死循环被限制在其中。CPU 和内存限制（rlimits）尚未实施。 |
| **权限强制** | 工具调用通过 `registry._invoke_raw()`，执行与 `registry.invoke()` 相同的权限检查和日志。 |
| **命名空间限制** | 只有已注册的工具在作用域内，无法访问 registry 内部。 |

## 调用追踪

每次 PTC 执行生成一个 `tr_ptc_` 调用 ID，该执行中的所有工具调用共享此 ID：

```python
registry.enable_logging()
registry.ptc.enable()

tool = registry.get_tool("programmatic_tool_call")
tool.run({"code": "print(add(a=1, b=2))"})

# 获取调用 ID
# registry.ptc.last_invocation_id
inv_id = registry.ptc.last_invocation_id  # "tr_ptc_a1b2c3d4"

# 查询此次执行的所有工具调用
log = registry.get_execution_log()
entries = log.get_entries(invocation_id=inv_id)
```

## 错误、限制与超时

在 PTC 代码中，工具调用失败会抛出 `ToolError`（`RuntimeError` 的子类），带有
`.tool`、`.error_type` 和 `.message` 属性。捕获 `RuntimeError` 后可以接着跑：

```python
try:
    data = search(query="...")
except RuntimeError as exc:
    print("search failed:", exc)
```

执行超时或失败时，`programmatic_tool_call` 会返回停止前已打印的输出。超时消息还会
指出当时正在调用的工具。被超时放弃的工具调用仍可能在主进程中跑完，并产生副作用。

## 配置

```python
# 总超时（默认 30 秒），包含工具调用耗时
registry.ptc.enable(timeout=60)

# 单次工具调用超时：慢调用抛出 error_type == "ToolTimeout" 的 ToolError，代码继续执行
registry.ptc.enable(tool_timeout=10)

# 每次执行最多应答的工具调用次数（超出的调用抛出
# error_type == "ToolCallLimit" 的 ToolError）
registry.ptc.enable(max_tool_calls=20)

# 不需要时禁用
registry.ptc.disable()
```

## 目标环境中的工具

通过 `toolregistry.environment` 注册的工具在自己的目标 Python 解释器中运行，
一个 PTC 程序可以组合来自不同环境、依赖互相冲突的工具。工具调用仍会在宿主中经
`registry._invoke_raw()` 执行，因此权限、启用状态与日志始终留在宿主侧，目标环境
不需要 SDK。

- **执行作用域**：嵌套调用会传播调用链、剩余截止时间与取消状态。PTC 编排不持有
  环境 worker 槽位；叶调用负责获取与释放 worker 容量。递归 PTC 会在入队前被拒绝
  （`RecursivePtcError`），持有必需叶槽位时的同步嵌套等待也会在入队前被拒绝
  （`NestedWaitDeadlockError`），而不是死锁。
- **严格值边界**：环境工具的参数与结果必须是 JSON 原生值。codecell 带标签的
  Python 类型（`datetime`、`date`、`time`、`timedelta`、`Decimal`、`UUID`、
  `Path`、`set`、`frozenset`、`bytes`、`bytearray`）、循环引用、非有限浮点数、
  非字符串键与不支持对象对目标工具**一律拒绝**——绝不静默改写——超过 codecell
  单值 1 MiB 上限的结果也会显式拒绝。嵌入式工具保留 codecell 值集合。
- **不重放**：放弃或超时的叶调用会在有界宽限内取消，并保留作用域状态直到环境请求
  进入终态清理；worker 丢失会报告结果未知，绝不重放调用。

完整边界与错误码见[托管目标环境](environments.md)。

## 依赖

PTC 需要 `codecell` 包（0.4.x，最低 0.4.1；`codecell>=0.4.1,<0.5.0`）：

```bash
pip install toolregistry[ptc]
```

## PTC 的限制

- **无法调用未注册的工具** — 只有命名空间注入的工具可用
- **无法在执行间保持状态** — 每次 `execute()` 在新子进程中运行
- **无法直接访问文件或网络** — 验证器会拒绝常见写法，但程序可以绕过。I/O 要通过已注册的工具完成；运行不可信代码时请使用外部沙箱。
- **无法导入任意 Python 包** — 只允许[安全的计算模块](https://github.com/Oaklight/codecell#validators)

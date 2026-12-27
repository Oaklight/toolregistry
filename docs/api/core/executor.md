# Executor 后端

`executor` 包提供可插拔的执行后端，用于运行工具函数，支持并发、取消和超时。

## 概述

executor 包基于纯 `Callable + dict` 参数运行，**零导入** toolregistry 内部类型。`ToolRegistry.execute_tool_calls()` 自动将工具调用转换为此接口。

### 架构

```
ToolRegistry.execute_tool_calls()
    ↓
从 Tool 提取 callable + arguments
    ↓
backend.submit(fn, kwargs, timeout=...)
    ↓
ExecutionHandle（cancel、status、result、progress）
    ↓
收集结果 → ResultList
```

## 后端

### ThreadBackend

线程池执行器，支持通过 `ExecutionContext` 实现**协作式取消**。

```python
from toolregistry.executor import ThreadBackend

backend = ThreadBackend(max_workers=4)
handle = backend.submit(my_func, {"x": 1, "y": 2}, timeout=10.0)
result = handle.result()
backend.shutdown()
```

特性：

- 通过 `ExecutionContext` 实现协作式取消
- 通过 `handle.on_progress(callback)` 报告进度
- 自动将异步函数包装为同步
- 自动注入 `_ctx: ExecutionContext` 参数

### ProcessPoolBackend

进程池执行器，使用 **cloudpickle 序列化**实现真正的并行。

```python
from toolregistry.executor import ProcessPoolBackend

backend = ProcessPoolBackend(max_workers=4)
handle = backend.submit(my_func, {"x": 1, "y": 2}, timeout=10.0)
result = handle.result()
backend.shutdown()
```

特性：

- 跨进程的真正并行执行
- 使用 cloudpickle 序列化传输函数
- 自动将异步函数包装为同步
- 支持执行截止时间和 worker 故障恢复；调用方持有的上下文不会跨进程共享
- 结果需要从 worker pickle 回父进程；无法 pickle 的结果会抛出 `UnpicklableResultError`（从 `toolregistry.executor` 导出），说明进程边界的约束，而不是裸露的 `pickle` 错误

## ExecutionContext

工具函数可通过声明 `_ctx: ExecutionContext` 参数来支持协作式取消和进度报告：

```python
from toolregistry.executor import ExecutionContext

def long_running_task(data: list, _ctx: ExecutionContext) -> str:
    for i, item in enumerate(data):
        _ctx.check_cancelled()  # 如果已取消则抛出 CancelledError
        process(item)
        _ctx.report_progress(fraction=(i + 1) / len(data), message=f"步骤 {i+1}")
    return "done"
```

注册表在每个入口（`invoke`、`ainvoke`、`execute_tool_calls`、`aexecute_tool_calls`）检测到 `_ctx` 参数时自动注入上下文。`_ctx` 不属于工具的 JSON Schema，调用方**不需要**把它当作参数传递。

若要观察或取消某一次调用，可自行创建上下文并通过 `context=` 传入：

```python
ctx = ExecutionContext()
ctx._add_progress_listener(lambda report: print(report.message))
result = registry.invoke("long_running_task", {"data": items}, context=ctx)
# 在另一个线程中：ctx.cancel()  （ctx._request_cancel() 仍然可用）
```

process 后端无法跨进程共享上下文，因此会忽略 `context=`，并给工具一个新的上下文。

**关键方法：**

| 方法 | 描述 |
|------|------|
| `cancelled` | 属性：如果已请求取消则为 `True` |
| `check_cancelled()` | 如果已取消则抛出 `CancelledError` |
| `report_progress(fraction, message, detail)` | 发出进度更新 |
| `report_result(detail)` | 发出部分结果，但不完成执行 |
| `cancel()` | 请求协作式取消（幂等、线程安全）；环境绑定句柄会收到环境 `cancel` 请求 |

对于环境绑定工具，调用方传入的 `context=` 会桥接到宿主侧 `EnvironmentExecutionHandle`：进度报告转发给宿主监听器，`ctx.cancel()` 协作式取消目标调用，`ToolMetadata.timeout` 成为 worker 侧执行截止时间。`ExecutionContext` 对象绝不会被序列化或发送到目标 worker。见[托管目标环境](../../usage/environments.md)。

## ExecutionHandle

由 `backend.submit()` 返回。用于控制和观察正在运行的执行。

| 方法 | 描述 |
|------|------|
| `result(timeout)` | 阻塞直到获取结果或超时；超时不会取消执行 |
| `result_async(timeout)` | 异步等待结果，不阻塞 event loop |
| `cancel()` | 请求取消 |
| `status()` | 返回 `HandleStatus`（PENDING、RUNNING、COMPLETED、FAILED、CANCELLED） |
| `on_progress(callback)` | 注册进度监听器 |
| `execution_id` | 此次执行的唯一标识 |

## ExecutionBackend Protocol

可通过实现 `ExecutionBackend` 协议来创建自定义后端：

```python
from toolregistry.executor import ExecutionBackend, ExecutionHandle

class MyBackend:
    def submit(self, fn, kwargs, *, execution_id=None, timeout=None) -> ExecutionHandle:
        ...

    def shutdown(self, wait=True) -> None:
        ...
```

## ExecutionEngine 与渐进观察

`toolregistry.api.ExecutionEngine` 可拥有供多个注册表共享的池。创建方负责关闭；借用方不会关闭这些池。`toolregistry.api` 和 `toolregistry.contracts.*` 提供稳定的重导出门面，现有导入路径不变。

符合条件的原生协程使用持久运行时。可选驻留 worker 组保留固定注册快照和连接亲和性，并提供有界准入、截止时间、取消和故障 worker 恢复。驻留状态不会隐式迁移，结果不明的 worker 失败不会重放。

`ExecutionContext.report_result()` 与进度更新一样发出部分结果。观察器是同步的，应保持简短；在支持的后端上，`on_progress()` 返回取消订阅函数。后期观察最多保留 64 条事件，不是持久或无损日志。

## 与 ToolRegistry 集成

后端通过 `ToolRegistry` 透明使用：

```python
from toolregistry import ToolRegistry, ToolMetadata, Tool

registry = ToolRegistry()

# 设置默认执行模式
registry.set_default_execution_mode("thread")  # 或 "process"（默认）

# 单次调用覆盖
results = registry.execute_tool_calls(tool_calls, execution_mode="thread")

# 通过 ToolMetadata 强制超时
tool = Tool.from_function(slow_func, metadata=ToolMetadata(timeout=5.0))
registry.register(tool)

# 并发安全控制
tool = Tool.from_function(unsafe_func, metadata=ToolMetadata(is_concurrency_safe=False))
registry.register(tool)
# 当批次中任何工具非并发安全时，整个批次顺序执行
```

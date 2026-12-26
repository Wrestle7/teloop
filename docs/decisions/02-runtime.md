# 02　统一运行入口时，谁拥有配置、工作副本和验收结论

## 三个入口为什么不能只共享一个工厂函数？

原来 CLI、v1 服务和评测器分别构造沙盒、工具、记忆、计划、验证器和客户端。一个可观察差异是 Web 工具注册曾漏传 `edit_feedback`。构造函数可以消除这类遗漏，仍需指定谁在异常、取消和部分初始化后回收资源。评测还有额外约束，模型与 MCP 必须在隐藏测试进入工作副本前退出，评测器却还要持有同一个候选版本。

现在各入口只构造 [RunSpec](../../src/agent_harness/runtime/spec.py)。[open_run](../../src/agent_harness/runtime/executor.py) 持有两层生命周期。

1. 外层持有沙盒、权限策略、计划、记忆与独立验证器。入口退出时回收副本。
2. 内层使用 `AsyncExitStack` 管理 stdio MCP 和模型。执行 `session.run()` 才建立模型连接，离线配置与工具验收无需密钥。无论正常结束、抛错还是取消，内层先清理。评测器随后独立补验公开测试、导出净变化、按需注入隐藏用例。单个会话不能二次运行。

我们还实测了 LangGraph。8 对真实题库的四步检查都给出一致结果，图相对原生调用的调度开销中位差为 +2.166 毫秒，总耗时中位差为 −19.231 毫秒，主要波动来自 pytest。没有足够依据宣称谁端到端更快。当前选择原生异步上下文的理由是所有入口共享一套资源归属，且现阶段的执行顺序固定。[实验设计、原始指标与复跑方法](02-comparison.md)列出了两种调度方式的局限。

## MCP 握手中途被取消，外层退出栈能回收进程吗？

外层的 `enter_async_context` 只有在 `__aenter__` 成功返回后才登记退出回调。stdio 子进程和客户端会话在握手之前已经建立。如果握手期间收到取消，外层还没有对应的回收入口。另一个容易忽略的细节是 `asyncio.CancelledError` 不由 `except Exception` 捕获。

[MCP 客户端](../../src/agent_harness/tools/mcp_client.py)在当前任务内用临时退出栈登记传输和会话，成功后调用 `pop_all()` 转交所有权。握手取消时，在进入这些上下文的同一个任务内按逆序关闭。实测服务的迟到响应有时会触发 AnyIO 接收流关闭异常。仅在明确收到取消后，单个 `BrokenResourceError` 或完全由此异常组成的异常组会附加为取消诊断。混合异常组原样上抛，其他资源回收错误不会被取消状态覆盖。

[启动期回归](../../tests/test_mcp_startup.py)启动项目实际使用的 FastMCP 只读服务。子进程写出真实 PID 并持有存活锁，在开始处理握手前由另一把文件锁同步。父进程确认该 PID 存在后触发取消并释放握手锁，核验任务保留取消异常、PID 消失、存活锁可立即重获以及沙盒已清理。测试不接入模型。

## 配置已经 frozen，为什么还要重新校验和复制？

`frozen` 限制字段重新赋值，已有的 `profiles` 字典仍可被修改。`model_copy(update=...)` 也允许放入未经验证的字段。运行规范在收单时先验证基础配置，再合并允许覆盖的字段并重建嵌套模型。v1 使用服务端配置作为上限，拒绝放大步数、覆盖路径或从强制 Docker 降级到 local。受控命令的自动许可还要求开发模式、Docker 和自动批准测试同时满足。

快照把非凭据配置序列化为不可变字符串，将模型档案逐个深复制并放入元组。每次读取 `spec.config` 都重建一份独立的映射。即使清空原配置或某次返回的字典，后续取值也不变。实际记忆文件、工作仓库、日志和显式输出位置在收单时固定，旧检查点仍能以原始 `memory_file` 配置核对身份。

公开配置展示生效模型、沙箱、预算、模式和需求摘要。实际注册的工具、权限及本轮选中的工具在 `run_started` 记录。运行绑定摘要覆盖任务、来源、配置、原仓路径和非密钥模型档案，省略尝试 ID、输出位置和密钥。它用于识别执行参数。工作副本文件、实际工具定义和初始消息另由检查点绑定。原始本地 Trace 含任务和工具输出，不能直接当作公开接口。

## 为什么不返回单一的 success？

| 维度 | 记录 | 典型情况 |
|---|---|---|
| 控制 | `outcome.control` | 取消时可能还没有模型摘要 |
| 停止 | `outcome.stop_reason` | 耗尽步数的执行仍保持 max_steps |
| 验证 | `outcome.verification` | 按当前版本记录公开、映射需求与隐藏结果，未执行和未配置分别呈现 |
| 交付 | `outcome.artifact`、`patch_error` | 导出失败保留模型结论和测试成绩 |

CLI 仍保留原有命令、检查点、补丁输出与退出码。评测器沿用原试次 ID 和独立终验，v1 保留断线取消语义。托管服务需要在这四个维度之外单独持久化审批、取消和重连事件。

## 如何限制真实模型测试成本？

单机运行和评测共用 `--max-output-tokens` 或环境变量 `AGENT_MAX_OUTPUT_TOKENS`，控制单次回复上限。未设置时沿用模型默认行为。`deepseek-flash` 和 `deepseek-v4-flash` 按 [DeepSeek 的思考模式接口](https://api-docs.deepseek.com/guides/thinking_mode/)关闭思考，原有其他模型设置不变。[新装配置示例](../../.env.example)使用 Flash，既有环境继续按原配置选模型。

价格从当前模型和时段取得，分别配置 `DEEPSEEK_INPUT_PRICE_PER_1M`、`DEEPSEEK_CACHED_INPUT_PRICE_PER_1M`、`DEEPSEEK_OUTPUT_PRICE_PER_1M`。优先使用 `prompt_cache_hit_tokens`，缺失时读取标准 `prompt_tokens_details.cached_tokens`。两者不相加。缺失、负值或超过输入总量的缓存数均按全部未命中估计。未指定缓存单价沿用原统一输入单价。估算与实际账单需分开记录。

[计价和配置测试](../../tests/test_runtime_settings.py)用已归档的实际 Token 数核对公式，未改写原计价数据。[三入口测试](../../tests/test_runtime_consistency.py)核对沙盒、真实 MCP、工具定义和权限。复验命令如下。

```powershell
python -m pytest -p no:cacheprovider -ra tests/test_runtime_settings.py tests/test_runtime_consistency.py tests/test_runtime_adapters.py tests/test_checkpoint.py tests/test_paid_probe.py
python -m pytest -p no:cacheprovider -ra tests/test_mcp_startup.py tests/test_mcp_bridge.py
```

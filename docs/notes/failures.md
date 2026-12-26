# 踩坑与故障排查日志（`failures.md`）

> 本文件记录 `teloop` 在 v1 最小故障演示、日常调试与 v2 故障注入中的真实 Bug 与工程演进案例。固定结合 **演进叙事（最初做法 → 暴露问题 → 改进取舍）** 与 **排障四要素（现象 / Trace 定位 / 根因 / 修复）**，可直接转化为简历亮点与面试故事。

---

## 记录模板

```markdown
### [YYYY-MM-DD] 模块名：简短故障标题
- **故障标签**（可选，后续深度评测对齐 6 类标签）：`PLANNING_ERROR` / `TOOL_SCHEMA_HALLUCINATION` / `CONTEXT_LOSS` / `PREMATURE_STOP` / `SANDBOX_TIMEOUT` / `VERIFIER_HACK` / `INFRA`
- **最初简单做法**：最开始怎么设计的（或假设了什么正常路径）
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：对外表现（报错信息、退出码、Token 异常飙升、超时残留等）
  - Trace 定位：在 `traces/<run_id>.jsonl` 的哪一步（`step` / `event_type`）看到什么异常信号（贴关键 2–5 行摘要）
- **根因**：代码、并发或协议层面的真正原因
- **改进后的做法与取舍（修复）**：具体改动、为什么选这个方案（备选方案有什么代价）、回归测试与防复发护栏
```

---

## 故障记录

### [2026-11-26] sandbox/process：Windows 下 `run_pytest` 超时派孙进程残留与输出管道挂起
- **故障标签**：`SANDBOX_TIMEOUT`
- **最初简单做法**：直接用 `asyncio.wait_for(proc.communicate(), timeout=...)`，超时后调用 `proc.kill()` 杀子进程。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `tests/test_sandbox_and_tools.py::test_run_pytest_timeout_kills_entire_process_tree` 与最小故障演示 `fault-demo-001` 中，构造死循环测试并派生 `subprocess.Popen` 孙进程 `sleep(60)`。若只杀外层 `pytest` 进程，Windows 上孙进程会残留后台占用 CPU 并锁死沙盒临时目录文件句柄；同时如果子进程疯狂刷屏，`communicate()` 无上限缓冲可能撑爆内存。
  - Trace 定位：`fault-demo-001` 第 `step=4` 依次记录了 `permission_check`（`high_risk`, `allowed=true`）与 `tool_result`：
    - `{"step":4,"event_type":"tool_result","payload":{"name":"run_pytest","ok":false,"error_type":"timeout","duration_ms":1492.74,"exit_code":null,"content":"pytest 执行超时（>1.2s），已强杀整棵进程树（killed_process_tree=True）..."}}`
- **根因**：Windows 的 `TerminateProcess`（即 `proc.kill()`）默认只终止单个 PID，不会级联终止该进程派生出的子孙进程；且 `communicate()` 默认无字节上限。
- **改进后的做法与取舍（修复）**：
  - `src/agent_harness/sandbox/process.py` 在创建子进程时隔离进程组（Windows `CREATE_NEW_PROCESS_GROUP` / POSIX `start_new_session=True`），超时后调用 `kill_process_tree()`（Windows 用 `taskkill /F /T /PID`，POSIX 用 `os.killpg`），同时用 `_read_stream_capped` 按 512KB 上限增量读取输出并强制 `PYTHONUTF8=1` 防 Windows GBK 乱码。
  - 备选方案是引入第三方 `psutil` 遍历杀进程或直接上 Docker；v1 为保持零额外依赖与毫秒级启动，选标准库 + 系统 `taskkill /T`，并通过单测核验孙进程 PID 确已退出且沙盒 `cleanup()` 无锁清理。

### [2026-11-26] tools/permissions：交互式高危确认超时的线程滞留边界（刻意留档，v2 演进）
- **故障标签**：`INFRA`
- **最初简单做法**：`InteractivePermissionPolicy.authorize()` 使用 `asyncio.wait_for(asyncio.to_thread(self.input_fn, prompt), timeout=60)` 实现终端高危确认超时自动拒绝（Fail-Closed）。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `test_three_tier_permissions_and_fail_closed` 中，模拟 `_slow_input` 超时（`confirm_timeout_sec=0.05`）后，协程能立即返回 `error_type="permission_denied"` 并继续运行；但在真实终端调用阻塞 `input()` 时，Python 无法强杀已启动的 OS 线程，超时后旧线程仍会滞留等待回车，若连续多次超时，多个后台线程会竞争 `stdin`。
  - Trace 定位：单次超时能正常在 `permission_check` 记录 `allowed=false` 与超时原因，不阻塞主协程。
- **根因**：CPython 的线程没有强制取消机制，阻塞式 `sys.stdin.readline()` 不会响应协程取消。
- **改进后的做法与取舍（修复）**：
  - v1 阶段保留该轻量实现（CLI 交互场景极少连续无人值守超时，且批量评测走 `AutoApprovePolicy` 不触碰 `stdin`）；
  - 当前 Web 服务在临时副本中执行工具，可选 Docker 运行 pytest。服务使用白名单 `AutoApprovePolicy`，高风险操作仅放行 `run_pytest`，修改仍经过测试文件保护。面向生产环境的人工审批可再接入异步审批队列。
  - 同步留档一条防作弊提醒：11/28 实现“禁止修改测试文件”的 `write_guard` 时，必须先经 `sandbox.resolve_path()` + `to_relative_posix()` 规范化路径，绝不能直接对原始参数做 `startswith("tests/")`，否则会被 `./tests/...` 或 `src/../tests/...` 绕过。

### [2026-11-26] loop/engine：重复工具调用鬼打墙（含 JSON 键序变化）与 A-B-A-B 振荡边界
- **故障标签**：`PLANNING_ERROR`
- **最初简单做法**：只用 `max_steps=20` 硬兜底，或直接拿模型返回的原始字符串 `arguments_raw` 比对重复。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `tests/test_agent_loop.py::test_agent_loop_detects_repeated_calls_ignoring_json_key_order` 与最小故障演示 `fault-loop-001` 中，模型第 1 轮发 `{"path":"app.py","start_line":1}`、第 2 轮换了键序发 `{"start_line":1,"path":"app.py"}`、第 3 轮再发相同调用。若直接比较原始字符串会漏检，白跑满 `max_steps`；且归因混成 `max_steps`，看不出模型早已卡死。
  - Trace 定位：`fault-loop-001` 第 `step=3` 在真正执行第 3 次工具前即落盘熔断信号：
    - `{"step":1,"event_type":"tool_call","payload":{"id":"r1","name":"read_file","arguments_raw":"{\"path\":\"app.py\",\"start_line\":1}"}}`
    - `{"step":2,"event_type":"tool_call","payload":{"id":"r2","name":"read_file","arguments_raw":"{\"start_line\":1,\"path\":\"app.py\"}"}}`
    - `{"step":3,"event_type":"guardrail_triggered","payload":{"reason":"loop_detected","consecutive_repeats":3,"signature":["read_file:{\"path\":\"app.py\",\"start_line\":1}"]}}`
    - `{"step":3,"event_type":"run_finished","payload":{"stop_reason":"loop_detected","budget":{"steps_used":3}}}`
- **根因**：大模型生成的 JSON 键顺序与空白不固定，直接字符串判重易漏检；同时只靠最大步数无法区分“正常推进但步数不够”与“原地空转”。
- **改进后的做法与取舍（修复）**：
  - `src/agent_harness/loop/engine.py` 在 `_canonicalize_call()` 中先解析 JSON 再以 `sort_keys=True` 归一化参数指纹，连续达到 `loop_repeat_threshold=3` 时在执行工具前立刻以 `StopReason.LOOP_DETECTED` 刹车。
  - **刻意留档的工程边界**：当前指纹只检测**连续相邻轮**完全相同（A-A-A）；若模型陷入 **A-B-A-B 两步交替振荡**（如交替读 `a.py` 与 `b.py`），会跳过 `LOOP_DETECTED` 最终落入 `MAX_STEPS` 兜底。v2 故障注入阶段（“反复读同一文件”场景）可升级为最近 K 轮滑动窗口频次/无进展检测。

### [2026-11-27] sandbox/process + verifier：1 秒内等长修复触发 CPython `.pyc` 旧缓存导致 `pytest` 偶发假失败
- **故障标签**：`INFRA`
- **最初简单做法**：沙盒内子进程直接运行 `sys.executable -m pytest -q`，未关闭 Python 字节码缓存（`.pyc`）。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `tests/test_verifier_and_errors.py::test_verifier_rejects_premature_finish_then_passes_after_real_fix` 实测中，Step 1 考官跑 `pytest` 失败（源码 `return a - b`）→ Step 2 在几毫秒后把 `a - b` 改成 `a + b` → Step 3 再次跑 `pytest` 验收，结果**偶发失败**（同一测试跑 3 次，前 2 次红、第 3 次绿！）。
  - Trace 定位：Step 2 `tool_result` 明确显示 `edit_file` 已成功把 `a - b` 改为 `a + b`（`ok=true`），但紧接着 Step 3 的 `verifier_check` 依然报错 `assert -1 == 5`，把正确修复打回。
- **根因**：CPython 的 `.pyc` 文件头默认只校验 **整数秒级 `mtime` + 文件字节长度**。当 Agent 在 Step 1 跑完 `pytest` 生成 `calc.cpython-311.pyc` 后，在**同一秒内**把 `a - b` 替换成**字节数完全相同**的 `a + b`（同为 5 字节），Step 3 的 `pytest` 看到 `mtime`（整数秒）与 `size` 都没变，直接加载了旧 `.pyc` 字节码，完全忽略了磁盘上的新源码！只有跨过整数秒边界时才碰巧重新编译通过。
- **改进后的做法与取舍（修复）**：
  - 在 `src/agent_harness/sandbox/process.py` 的 `run_subprocess_in_sandbox()` 中统一注入环境变量 `PYTHONDONTWRITEBYTECODE=1`（同时配合 `importlib` 零缓存开销，且不会在沙盒里产生多余 `__pycache__`）。
  - 备选方案是每次 `edit_file` 后手动删 `__pycache__` 或 `time.sleep(1.1)`；前者漏掉动态生成缓存、后者白白拖慢评测速度，注入 `PYTHONDONTWRITEBYTECODE=1` 零副作用且根治，回归连跑 100% 稳定通过。

### [2026-11-27] loop/verifier + errors：假交卷打回、测试篡改防作弊与报错分类重试（含写超时边界留档）
- **故障标签**：`VERIFIER_HACK`
- **最初简单做法**：Agent Loop 只要看到模型不再调工具就直接标 `COMPLETED`；且未区分 400 协议错与 429/网络抖动，所有 LLM 异常一律直接停止。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `fault-verifier-001` 与 `tests/test_verifier_and_errors.py` 中模拟 4 类故障——① 临时 `ConnectionError`；② 绕弯路径 `./tests/test_calc.py` 企图改测试；③ 未修源码直接假交卷；④ 绕开 `edit_file` 直接篡改测试文件。
  - Trace 定位：依次记录 `llm_retry`（退避重试成功）、`permission_check(allowed=false, 禁止修改受保护的测试文件)`、`verifier_check(passed=false, reason="pytest_failed")` 打回、以及 `guardrail_triggered(reason="test_tampered")` 拦截作弊。
- **根因**：模型存在“提前宣称完成”和“修改测试用例过检（Reward Hacking）”两类固有风险；网络抖动与客户端协议错若不分类会导致要么脆弱早退、要么对 400 无效空重试。
- **改进后的做法与取舍（修复）**：
  - `verifier.py` 落地“事前路径归一化 `write_guard` + 事后运行前后双次 SHA-256 指纹复核 + 独立全量 `pytest`”闭环；`errors.py` 落地 4 类报错分类与指数退避重试；`builtin.py` 为 `edit_file` 接入写超时状态探针（防超时重发产生重复副作用）。
  - **刻意留档的工程边界**：若某任务仓库测试代码故意在 `tests/` 目录下写运行时临时输出文件（例如 `tests/output.txt`），开局后新增文件会被 `TestIntegritySnapshot` 视作“未授权新增测试文件”拦截——v1 按标准约定要求测试输出写入 `tmp_path`，后续如需兼容遗留仓库可在 `is_test_rel_path` 中收窄为仅保护 `.py`/`.ini` 测试文件。

### [2026-11-27] context/manager：273KB 超大 `pytest` 日志头尾截断与旧输出折叠的 Prefix Cache 权衡
- **故障标签**：`CONTEXT_LOSS`
- **最初简单做法**：工具输出与考官打回日志原样塞进 `messages`，且不折叠历史旧工具结果。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `fault-context-001` 与 `tests/test_context_manager.py` 中构造打印 4,000 行噪音后断言失败的测试，单次 `run_pytest` 输出高达 **273,469 字符（~273KB）**；且此前 `AgentLoop` 考官打回路径（`ver.output`）漏过截断，一旦验收失败吐出 200KB 日志仍可能触发 API 400 撑爆上下文。
  - Trace 定位：接入 `ContextManager` 后，`fault-context-001` 真实记录：
    - `{"step":1,"event_type":"context_truncated","payload":{"tool_call_id":"c1","name":"run_pytest","original_chars":273469,"final_chars":1500,"omitted_chars":272021}}`
    - `{"step":4,"event_type":"context_masked","payload":{"masked_count":1,"chars_before":4503,"chars_after":3049,"chars_saved":1454}}`
- **根因**：`pytest` 核心断言报错位于输出末尾，若只做头部截断会丢掉报错；而将旧工具结果全量留存会导致每轮 Input Token 滚雪球暴涨。
- **改进后的做法与取舍（修复）**：
  - `src/agent_harness/context/manager.py` 实现 40% 头 + 60% 尾的严格上限截断，并在 `engine.py` 同时覆盖工具结果与考官打回日志；同时实现可开关的 Observation Masking（保护最近 `keep_recent_tool_messages=2` 条、跳过短文本、绝不删除 `tool_call_id`）。
  - **刻意留档的工程边界（Prefix Cache 权衡）**：每一轮一旦有新的旧 `role="tool"` 跌出保护窗口被改成占位符，都会改动该位置之后的消息前缀，可能短暂降低服务端 **KV/Prefix Cache** 命中率。工业界高吞吐优化通常采用“分批/滞后折叠”（例如攒满 N 轮再一次性折叠旧窗口，而不是每步微调前缀）；v1 先保持按步折叠简单清晰，在 `11/30` 实测 A/B Token 收益，作为面试深入讨论点留档。

### [2026-11-29] tools/mcp：stdio MCP Server 子进程 `runpy` 重复导入警告与跨进程错误类型保真
- **故障标签**：`INFRA`
- **最初简单做法**：在 `tools/__init__.py` 中直接 re-export `mcp_server.py` 的工厂函数，并用 `python -m agent_harness.tools.mcp_server` 启动 stdio MCP Server。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `fault-mcp-001` 跨进程演示启动 `mcp_server` 时，`stderr` 报出 `<frozen runpy>:128: RuntimeWarning: 'agent_harness.tools.mcp_server' found in sys.modules after import of package 'agent_harness.tools'`；此外如果 MCP Server 只把异常字符串返回而不带标签，客户端很难区分越界攻击（`path_violation`）与普通工具错误。
  - Trace 定位：修复后 `fault-mcp-001` 干净运行并准确还原跨进程故障类型：
    - `{"step":1,"event_type":"tool_result","payload":{"name":"grep","ok":true,"content":"app.py:2: return 'hello mcp'","duration_ms":5.3}}`
    - `{"step":2,"event_type":"tool_result","payload":{"name":"read_file","ok":false,"error_type":"path_violation","duration_ms":2.48}}`
    - `{"step":3,"event_type":"tool_result","payload":{"name":"read_file","ok":false,"error_type":"validation_error","duration_ms":0.06}}`
- **根因**：`python -m pkg.mod` 会先加载父包 `pkg/__init__.py`，若父包提前导入了 `mod`，会导致模块在真正作为 `__main__` 执行前已进入 `sys.modules`。
- **改进后的做法与取舍（修复）**：
  - 从 `tools/__init__.py` 移除对 `mcp_server` 的 eager import，消除 `RuntimeWarning`；
  - `mcp_server.py` 失败时统一抛出带 `[error_type]` 前缀的错误，`mcp_client.py` 桥接层正则解析精确还原 `path_violation` / `validation_error`，并用动态 Pydantic `extra="forbid"` 在客户端侧提前拦下错填字段（如 `file_path` 耗时仅 `0.06ms`，省掉一次跨进程 RPC）。
  - **刻意留档的工程边界**：`_json_schema_type_to_python` 当前覆盖常见基础类型与 `anyOf` 可空联合，暂不递归展开极复杂的嵌套 `$ref` / `oneOf` JSON Schema（若接入此类复杂第三方 MCP Server，客户端会优雅退化为 `Any` 交由服务端校验兜底）。

### [2026-11-29] loop/llm + evals：真实 502 故障暴露的“双层重试放大（Retry Amplification）”与评测批次熔断缺失
- **故障标签**：`INFRA`
- **最初简单做法**：`OpenAICompatibleLLMClient` 初始化 `AsyncOpenAI` 时沿用默认 `max_retries=2`，同时外层 `call_llm_with_retry()` 又配了 `max_retries=3`；评测跑批 `run_eval_suite()` 对单试次异常做了隔离，但没有跨试次的连续基础设施故障熔断。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `11/29` 启动课题组 Qwen 5×3 A/B 真实评测（`eval-20261129-111148-aacf31`）时，远端网关恰好返回 `502 Bad Gateway`。结果单趟失败耗时长达 **~70 秒**，且评测脚本持续空跑下一趟（若不人工取消将白耗 ~35 分钟）。
  - Trace 定位：查看 `eval-20261129-111148-aacf31-masking_off-task_01_rate_limiter-t1.jsonl`，每两次 `llm_retry` 之间间隔高达 **~17 秒**（远大于我们设置的 `0.5s / 1.0s / 2.0s` 退避）：
    - `11:11:48` `llm_request` → `11:12:05` `llm_retry(attempt=1, delay_sec=0.5, 502)` → `11:12:22` `llm_retry(attempt=2, delay_sec=1.0, 502)` → `11:12:39` `llm_retry(attempt=3, delay_sec=2.0, 502)` → `11:12:58` `llm_error(502)`。
- **根因**：① `openai` SDK 默认内置 `max_retries=2`，与我们自研的 `call_llm_with_retry(max_retries=3)` 发生**乘法嵌套放大**，单次 `step=1` 实际悄悄发了 $(1+2)\times(1+3)=12$ 次 HTTP 请求，且 SDK 内层重试对 JSONL Trace 完全不可见；② 评测引擎在连续 0-token `StopReason.ERROR` 时缺少批次级早停熔断。
- **改进后的做法与取舍（修复）**：
  - 在 `src/agent_harness/loop/llm.py` 中显式设置 `AsyncOpenAI(..., max_retries=0)`，将重试控制权与可观测性 100% 收归自研 `call_llm_with_retry()`；
  - 在 `src/agent_harness/evals/runner.py` 中新增 `max_consecutive_infra_errors=3` 批次级熔断（连续 3 趟 0-token 基础设施错即提前收尾并落盘已有明细），同时将 `summary.final_answer` 透传写入 `TrialResult.error`。


### [2026-11-29] context/manager + loop/engine：5×3 真实 A/B 评测暴露“折叠保护窗口过小引发 3 文件上下文抖动（Context Thrashing）”
- **故障标签**：`CONTEXT_LOSS` / `PLANNING_ERROR`
- **最初简单做法**：`ContextPolicy` 默认将旧输出折叠保护窗口设为 `keep_recent_tool_messages=2`，占位符写着“如需原文请重新调用该工具”；同时 `AgentLoop` 的 `LOOP_DETECTED` 仅检测 1 步连续重复（`A-A-A`）。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 DeepSeek (`deepseek-chat`) 上运行首次 5 任务 × 3 次开/关折叠 A/B 真实评测（`eval-20261129-113906-f9c76b`，30 趟总花费约 $0.23）：
    - `masking_off`：**15/15（100.0% Pass@1）**，平均 4.80 步，平均 **14,791.5 tokens**（$0.0046/趟）；
    - `masking_on`（`keep=2`）：在仅需 2 个文件工作集的任务上成功大省 Token（如 `task_01_rate_limiter` 从 **14,569 → 8,237 tokens，省 43.5%**；`task_04_cart_discount` 从 **13,960 → 11,766 tokens，省 15.7%**）；但在需要同时看 3 个文件的 `task_03_lru_cache`（0/3）和 `task_05_task_dag`（0/3）上全部跑满 `max_steps=20` 失败，拉低整体 `Pass@1` 至 **53.3%（8/15）**、平均 Token 反飙至 **35,552.3**！
  - Trace 定位：检查 `eval-20261129-113906-f9c76b-masking_on-task_03_lru_cache-t1.jsonl`：
    - Step 1 读 `src/cache.py` + `tests/test_cache.py` → Step 2 读第 3 个文件 `src/stats.py`；
    - Step 3 触发 `context_masked(masked_count=1)` 把 `src/cache.py` 折掉 → 模型重读 `src/cache.py`；
    - Step 4 折掉 `tests/test_cache.py` → 模型重读 `tests/test_cache.py`；
    - Step 5 折掉 `src/stats.py` → 模型重读 `src/stats.py`；
    - 如此陷入 `cache.py → test_cache.py → stats.py` 三步周期抖动直至 Step 20 `max_steps`！
- **根因**：
  1. **经典工作集抖动（Thrashing）**：任务工作集为 3 个文件，但折叠保护窗口仅 `keep_recent_tool_messages=2`（`working_set > window`），读第 3 个文件必然把第 1 个刚读的源码折掉，叠加占位符提示“如需原文请重新调用”，直接诱发模型无限循环重读；
  2. **1 步判重漏检多步振荡**：`A → B → C → A → B → C` 周期为 3，绕过了仅查连续相邻轮（`A-A-A`）的 `LOOP_DETECTED`，一路空转烧满 20 步。
- **改进后的做法与取舍（修复方向）**：
  - 方案：将保护窗口按工作集需求调优（`keep_recent_tool_messages=4` + 优化占位符措辞不诱导重读），并将 `AgentLoop` 重复检测升级为支持周期性振荡（`A-B-A-B` / `A-B-C-A-B-C`）的滑动窗口检测，随后在同评测集复测验证。
- **复测验证结果（`eval-20261129-115259-7667d8`，commit `140f1fb`，DeepSeek `deepseek-chat` 5×3）**：
  - `keep_recent_tool_messages` 调优至 `4` + 周期振荡/滑窗反复重读检测上线后，复测结果全面翻盘：
    - `Pass@1`：**53.3% (8/15) → 100.0% (15/15)**（`task_03_lru_cache` 与 `task_05_task_dag` 均从 0/3 恢复至 3/3）；
    - 平均 Prompt Tokens：**14,003.4 (`masking_off`) → 12,926.5 (`masking_on keep=4`)，净省 7.7%**（`task_01` 单任务省 29.7%）；
    - 平均端到端延迟：**7.17s → 6.62s（-7.7%）**；平均单趟费用：**$0.004648 → $0.004315（-7.2%）**。

---

## v2 阶段：5 类边界故障注入演进复盘（`scripts/fault_injection.py`）

### [2026-12-08] 故障注入 1（tools/registry + sandbox）：通用慢工具挂起与 `run_pytest` 外层/内层超时竞态
- **故障标签**：`SANDBOX_TIMEOUT`
- **最初简单做法**：v1 只在 `run_pytest`、`edit_file` 与 MCP Client 内部各自写了超时逻辑，`ToolRegistry.execute()` 统一执行入口里直接 `await spec.handler(validated_args)`，没有外层统一超时兜底。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `scripts/fault_injection.py::scenario_1_tool_timeout` 中同时注入两类超时——① 任意自定义只读工具 `slow_external_check` 挂起 `asyncio.sleep(10)`；② `run_pytest` 内部测试死循环并派生 `sleep(30)` 孙进程。初版下自定义慢工具会无限挂死整个 `AgentLoop`；而如果简单给外层 `ToolRegistry` 设与 `run_pytest` 完全相同的超时秒数，又会出现外层 `asyncio.wait_for` 抢先取消协程、导致 `run_pytest` 内部来不及执行 `taskkill /F /T /PID` 清理孙进程的竞态风险。
  - Trace 定位（`runs/fault_injection/fault-01-tool-timeout.jsonl`）：
    - `[step=1] tool_result`: `name="slow_external_check"`, `error_type="timeout"`, `duration_ms=803`（由 `ToolRegistry` 统一兜底中止并回传模型）；
    - `[step=2] tool_result`: `name="run_pytest"`, `error_type="timeout"`, `duration_ms=1296`, `content` 含 `killed_process_tree=True`。
- **根因**：仅依赖各工具自律写超时，一旦接入新工具或第三方扩展极易遗漏；同时外层超时与内层子进程强杀如果秒数重叠会产生取消竞态。
- **改进后的做法与取舍（修复）**：
  - 在 `ToolRegistry.execute()` 增加统一的 `timeout_sec` 兜底（捕获 `asyncio.TimeoutError` 封装为 `error_type="timeout"` 回传模型自愈）；
  - 在 `AgentLoop` 的 `_resolve_outer_tool_timeout()` 中为 `run_pytest` 外层预留 `+5.0s` 余量，确保内层子进程超时与 Windows 进程树强杀永远先触发，外层只做最后保险丝。

### [2026-12-08] 故障注入 2（tools/registry + context）：270KB 大输出在上下文已截断，但 JSONL Trace 日志发生隐形膨胀
- **故障标签**：`CONTEXT_LOSS` / `INFRA`
- **最初简单做法**：`ContextManager.format_tool_output()` 在消息入队前把超长工具输出按 40% 头 + 60% 尾截断到 8KB，但 `ToolRegistry.execute()` 写 Trace 时直接 `payload=result.model_dump()`，把未截断的原始 `result.content` 整块写入了 JSONL 文件。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `scripts/fault_injection.py::scenario_2_huge_output_200kb` 注入 **270,086 字符（~270KB）** 带尾部 `AssertionError` 的失败日志。虽然发给 LLM 的上下文稳稳压在 2,000 字符内，但初版单条 `tool_result` 直接把 270KB 垃圾日志塞进 `.jsonl` 文件——长任务跑 10 步就能撑出 2~3MB 日志，后续接 `FastAPI + SSE` 推流时会拖慢序列化与前端渲染。
  - Trace 定位（`runs/fault_injection/fault-02-huge-output-200kb.jsonl`）：
    - `tool_result` 落盘 `trace_truncated=true`, `original_chars=270086`，整份 Trace 文件体积从 ~270KB 压降至 **4,465 字节（-98.3%）**；
    - `context_truncated` 落盘 `original_chars=270086`, `final_chars=2000`，且第 2 步发给 LLM 的消息完整保留了头部标记与尾部 `CRITICAL_TAIL_CLUE` 断言。
- **根因**：只对“发给模型的上下文”做了截断，遗漏了“可观测性存储/传输链路（Trace）”的容量护栏。
- **改进后的做法与取舍（修复）**：
  - 在 `ToolRegistry.execute()` 增加 `max_trace_content_chars`（默认 4,000 字符），超限时用 `_clip_trace_preview()` 保留头尾预览并记录 `original_chars` 与 `trace_truncated=True`，而返回给 `AgentLoop` 的 `result.content` 仍由 `ContextManager` 按上下文预算独立裁切，两层解耦互不干扰。

### [2026-12-08] 故障注入 3（memory/store）：跨主题高相似但正反冲突的 Memory 漏检与“盲注投毒”
- **故障标签**：`CONTEXT_LOSS` / `PLANNING_ERROR`
- **最初简单做法**：模块 1 初版 `LightweightMemoryManager._detect_conflicts()` 只对**完全相同 `topic`** 下的经验做冲突分组，且命中冲突后默认仍将两条矛盾经验都注入上下文（仅加文字提醒）。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `scripts/fault_injection.py::scenario_3_conflicting_memory` 中构造两条对任务 `修复 limiter.py 限流器时间窗口边界 Bug` 都有极高词项相似度的经验：`M_SEC`（`topic="rate_limiter"`，“必须按秒计算”）与 `M_MS`（`topic="rate_window"`，“不要用秒，按毫秒计算”，来自旧网关仓库），另附 1 条无冲突边界经验 `M_CLEAN`。因为两条矛盾经验的 `topic` 名字略有不同，初版冲突检测直接漏检，将“用秒”和“用毫秒”一并静默注入上下文诱导模型改错。
  - Trace 定位（`runs/fault_injection/fault-03-conflicting-memory.jsonl`）：
    - 升级后 `memory_loaded` 准确记录 `conflict_groups=[["M_MS", "M_SEC"]]`、`suppressed_conflict_ids=["M_SEC", "M_MS"]`、`lesson_ids=["M_CLEAN"]`；
    - `memory_warning` 明确落盘跨主题冲突告警与 `suppress` 屏蔽记录，最终发给 LLM 的提示词中不含任何矛盾旧经验，仅保留干净条目 `M_CLEAN`。
- **根因**：把 Memory 当成普通相似度检索（高分就注入），忽略了“高相似 ≠ 同语境有效”以及跨项目/跨命名导致的语义冲突。
- **改进后的做法与取舍（修复）**：
  - 升级 `_detect_conflicts()` 为“同 `topic` **或** `topic+tags` 高词项重叠（≥2 公共词或 Jaccard ≥ 0.35）”配合立场 `polarity` / 正反禁令线索与连通分量归并，精准抓出跨主题冲突；
  - 新增可配置 `ConflictPolicy`（`annotate` 打标警示 vs `suppress` 直接熔断屏蔽），在宁缺毋滥的高严谨场景下直接拦截冲突记忆（回归测试见 `tests/test_plan_and_memory.py` 与 `scripts/fault_injection.py`）。

### [2026-12-08] 故障注入 4（tools/registry + loop）：一次挂 30 个工具引发 Schema 膨胀与选错工具风险
- **故障标签**：`TOOL_SCHEMA_HALLUCINATION` / `CONTEXT_LOSS`
- **最初简单做法**：`AgentLoop` 启动时调用 `self.registry.to_openai_tools()`，把注册表里的全部工具 JSON Schema 每一轮原样传给 LLM。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `scripts/fault_injection.py::scenario_4_thirty_tools` 中一次性挂载 **30 个工具**（5 个核心编码工具 + 1 个强相关扩展工具 `rate_limit_inspector` + 24 个 `k8s/jira/slack/sql/billing` 等外部噪音工具）。不裁剪时单轮工具菜单就高达 **10,930 字符**，10 步长任务光工具说明书就要重复消耗 ~11 万字符输入，且大量同名近似工具显著推高模型误选工具的概率。
  - Trace 定位（`runs/fault_injection/fault-04-many-tools-30.jsonl`）：
    - `[step=0] tools_filtered`: `total_tools=30`, `selected_tools=10`, `filtered_out=20`, `schema_chars_before=10930`, `schema_chars_after=5340`, `schema_chars_saved=5590`（单轮立省 **51.1%** 工具 Schema 字符），同时完整保留 5 个核心工具与任务强相关的 `rate_limit_inspector`。
- **根因**：MCP / 插件生态很容易挂入数十上百个工具，全量平铺暴露给模型既烧钱又稀释注意力。
- **改进后的做法与取舍（修复）**：
  - 在 `ToolRegistry` 新增 `select_openai_tools(task, max_tools=12)`：将核心基础工具标记为常驻（`always_include` / `DEFAULT_CORE_TOOLS`），其余扩展工具按任务描述做轻量词项相关性打分取 Top-K；
  - **刻意留档的工程边界**：当前筛选在 `step=0` 基于初始 `task` 静态完成；若任务执行到中途才意外发现需要某个初始被剪掉的冷门工具，v2 后续可进一步演进为暴露一个 `search_tools` 元工具按需动态加载（Tool Search 模式）。

### [2026-12-08] 故障注入 5（loop/engine）：穿插 `run_pytest` 绕过旧版只读滑窗的“反复重读同一未改文件”
- **故障标签**：`PLANNING_ERROR`
- **最初简单做法**：v1 的无进展滑窗检测要求“最近 6 轮**全部**是 `read_file/grep`”，一旦中间夹杂任何其他工具就会打断统计；初版加未改文件计数时，又误按“全文件读取次数”计数，可能误杀 900 行大文件的正常分页读取。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `scripts/fault_injection.py::scenario_5_repeated_file_read` 中，模型按 `read_file("src/app.py") → run_pytest → read_file("src/app.py") → run_pytest → read_file("src/app.py")` 交替空转，文件始终未改一字节，但因为夹杂了 `run_pytest` 每次都重置了旧版纯只读滑窗；同时在自检时发现，如果按整文件次数拦截，正常顺序分页读 900 行文件（`1-200 / 201-400 / 401-600 / 601-800`）会被误杀。
  - Trace 定位（`runs/fault_injection/fault-05-repeated-file-read.jsonl`）：
    - `[step=3] redundant_read_detected`: 第 2 次重读未修改重叠区间时先落盘事件并在工具输出末尾附温和提醒（`自上次读取后未被修改`）；
    - `[step=5] guardrail_triggered`: 屡教不改第 3 次重读未改重叠区间，直接触发 `StopReason.LOOP_DETECTED` 熔断（比跑满 `max_steps=12` 少浪费 58% 步数）。
- **根因**：仅盯“连续纯只读窗口”容易被穿插的只读/测试动作打断，而粗暴按“文件总读次数”又会误杀合法的分页顺序读取。
- **改进后的做法与取舍（修复）**：
  - 在 `AgentLoop` 维护 `read_ranges_since_edit`（每个文件自上次成功 `edit_file` 以来已读过的行区间列表）：
    1. 只要 `edit_file` 成功修改该文件，立刻清空该文件的已读记录（改完重读零误杀）；
    2. 只要新读的行区间与已读区间**不重叠**（如大文件顺序分页 `1-200 → 201-400 → 401-600 → 601-800`），不计入重读（零误杀，见回归单测 `test_paginated_reading_large_file_not_misclassified_as_redundant_read`）；
    3. 一旦在未修改状态下反复重读**重叠行区间**，第 2 次先提醒自愈、第 3 次（`max_redundant_reads=3`）果断熔断。

---

## v2 阶段：12 任务梯度评测与长程 A/B 复测 Bad Case 归因

### [2026-12-08] evals + context/manager：扩容至 12 条梯度任务后固定窗口 `keep=4` 在 Hard 组全面坍塌（0/6）→ 工作集感知折叠拉回 6/6 并净省 11.1%
- **故障标签**：`CONTEXT_LOSS` / `PLANNING_ERROR`
- **最初简单做法**：沿用 v1 在 5 条短任务上调优出的固定计数窗口 `keep_recent_tool_messages=4`（未区分工具类型与活跃文件工作集）。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：将基准扩容至 **12 条梯度任务**（5 Easy + 4 Medium + 3 Hard，`task_01` ~ `task_12`）并在 DeepSeek `deepseek-chat` 上跑 **12 × 2 A/B 对照（`eval-20261208-053232-ee3d03`，48 趟，`max_steps=25`）**：
    - `masking_off`（基线）：**24/24（100.0% Pass@1）**，难度梯度清晰拉开——Easy 均 5.30 步（18,064 Prompt Tokens）→ Medium 均 6.88 步（41,910）→ Hard 均 **11.00 步（103,074 Prompt Tokens，`task_12` 单趟高达 166,976 Tokens）**；
    - 固定窗口 `masking_on (keep=4)`：整体 `Pass@1` 骤降至 **66.7%（16/24）**，**Hard 组 0/6 全挂**，全部 8 条失败 Bad Case 均为 `LOOP_THRASHING`（`loop_detected`）。
  - Trace 定位（`eval-20261208-053232-ee3d03-masking_on-task_10_mini_orm_query-t1.jsonl` & `task_12_template_engine-t1.jsonl`）：
    - `task_10` / `task_12` 工作集高达 **5–6 个文件**，超过 `keep=4` 固定窗口；Step 1–3 刚读完第 5、6 个文件，Step 4 就把最先读的 `expressions.py` / `test_template.py` 折掉，直接触发 5–6 文件循环重读；好在模块 2 新增的重叠重读与周期振荡防线在 **Step 7–10** 果断刹停（未空烧满 25 步）。
- **根因**：固定条数窗口无法区分“一次性噪音（如 8KB `grep` 列表、旧 `run_pytest`、已编辑旧源码）”与“正在同时参考的 5–6 个活跃源码文件”。
- **改进后的做法与复测验证（`eval-20261208-054419-c7006f`）**：
  - 在 `ContextManager` 新增**工作集感知折叠**（`keep_recent_tool_messages=2` + `protect_unique_read_files=6`）：`grep` / 旧 `run_pytest` / 已编辑文件旧版本立即折叠，同时保护最近 6 个尚未修改的唯一源码文件原文；
  - 同 12 任务 × 2 复测结果：
    - 整体 `Pass@1` 从 **66.7% (16/24) → 95.8% (23/24)**；
    - **Hard 组 `Pass@1` 从 0/6 (0%) → 6/6 (100%)**，且平均 Prompt Tokens 从基线 **103,074.2 → 91,634.7（净省 11.1%，其中 `task_10` 降 ~30%、`task_12 #2` 从 167k 降至 119k 省 29%）**；
  - **剩余唯一 Bad Case 拆解（`task_09_kv_transaction #1`，Step 15 `loop_detected`）**：
    - 拆 Trace 发现两处精细权衡：① 对同一文件需连续做 3 处修改时，`edit_file` 后立刻折叠旧 `read_file` 会诱发模型多花 1 步重读确认（也是短/中任务步数略升、总均值偏高的主因）；② Step 12 读 `1-110` 行、Step 13 翻页续读 `104-121` 行（7 行上下文衔接重叠）被当前严苛的“任意行重叠即计重读”命中（后续可将重复读判定收紧为“重叠比例 ≥ 50%”，避免误伤带上下文余量的分页阅读）。

### [2026-12-08] Qwen 的 20 题实验有 3 次公开测试通过、隐藏测试失败
- **故障标签**：`VERIFIER_HACK` / `PREMATURE_STOP` / `CONTEXT_LOSS`
- **最初简单做法**：全部测试用例均放在沙盒公开 `tests/` 目录内，且 `run_eval_suite()` 串行逐趟执行（40 趟 Qwen 串行需 ~30 分钟）。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：将基准扩容至 **20 题（5 Easy + 8 Medium + 7 Hard，`task_01` ~ `task_20`）**，全量配齐物理隔离的 `hidden_tests/`，并在 `runner.py` 接入 `asyncio.Semaphore(4)` 4 路并发 + `asyncio.Lock` 原子落盘，在课题组 **Qwen3.5-122B-A10B** 上跑 20 × 1 × A/B（40 趟，`eval-20261208-060124-989dd1`）：
    - **并发提速实测**：40 趟累计单趟耗时 **1,792 秒（~29.9 分钟）**，4 路并发实际墙钟仅耗时 **~8.7 分钟（提速 3.43×）**，且 `trials.jsonl` 40 行零损坏；
    - **复核结果**  `task_02_ini_parser` 两次均漏掉引号后的分号行尾注释，当时可见规格只写了井号，属于规格不一致，现已补全说明。`task_07_event_bus` 折叠组一次漏掉通配边界。历史试次原样保留，后续先记录 `HIDDEN_TESTS_FAILED` 再复核原因。
    - **跨模型折叠收益分化**：工作集感知折叠在单任务上大幅省 Token（`task_12` **-33.3%** 省 8.3 万 Tokens、`task_13` **-53.0%**、`task_16` **-27.6%**、`task_08` **-26.5%**），且将重叠重读门槛收紧至 ≥50% 后 20 趟零 `LOOP_THRASHING` 误杀；但 Qwen 在多处修改同一文件的 `task_09`/`task_10` 上同样印证了“改完即折旧源码诱发多步重读”的现象（两趟长尾拉高总体均值 +5.1%），为后续引入“按总字符阈值触发折叠 + 延迟折叠已改源码”提供了充分实证。
- **改进后的做法与取舍（修复）**：
  - `SandboxWorkspace` 通过 `DEFAULT_IGNORE_NAMES` 物理排除 `hidden_tests/`，评测器二阶段先做公开 SHA-256 + `pytest`，通过后再注入 `hidden_tests/` 终审；
  - `engine.py` 将未改文件重读判定收紧为“行区间重叠占比 ≥ 50%”，既保留防死循环能力又放行正常翻页衔接；
  - `runner.py` 以 `asyncio.Semaphore(concurrency)` + `asyncio.Lock` + `abort_event` 实现可控并发与 0-token 基础设施早停熔断。

### [2026-12-08] server/app + sandbox/process：FastAPI SSE 客户端断连触发 Starlette/anyio 二次取消导致并发槽位泄漏与子进程残留
- **故障标签**：`INFRA`
- **最初简单做法**：`StreamingResponse` 的 `finally:` 块先 `await asyncio.gather(agent_task)`，再 `async with slot_lock: active_tasks.pop(run_id)`；同时 `run_subprocess_in_sandbox()` 只捕获了 `asyncio.TimeoutError`，未捕获 `asyncio.CancelledError`。
- **故意造坑 / 实测暴露的问题（现象 + Trace 定位）**：
  - 现象：在 `tests/test_server_sse.py` 中起真实 Uvicorn TCP 服务，模拟客户端收到 `run_started` 后直接断开 TCP 连接。结果后台 LLM 确实被取消且沙盒也删了，但 `GET /health` 竟始终返回 **`active_runs == 1`**（并发槽位永久泄漏！连续断连 4 次后整台服务将永久返 429 拒绝服务）；同时如果在 `run_pytest` 执行期间取消协程，Windows 孙进程未被强杀会锁死临时目录句柄。
  - 根因：① Starlette `StreamingResponse` 检测到客户端断连时通过 `anyio.CancelScope` 取消生成器，在 `finally:` 块内任何未屏蔽的 `await`（如 `await asyncio.gather`）都会再次立即抛出 `CancelledError`，直接跳过后面的 `active_tasks.pop(run_id)`；② `run_subprocess_in_sandbox` 漏处理 `CancelledError`，导致子进程未被 `kill_process_tree`。
- **改进后的做法与取舍（修复）**：
  - 在 `server/app.py` 中将 `active_tasks.pop(run_id, None)` 改为无 `await` 的同步释放，并双保险写入 `_run_agent_job()` 与 `_sse_generator()` 两层 `finally:`，同时用 `asyncio.shield` 保护断连后的 SQLite `status="cancelled"` 收尾落盘；
  - 在 `sandbox/process.py` 增加 `except asyncio.CancelledError:` 分支立即强杀整棵子进程树并关闭输出读取协程，在 `loop/engine.py` 补写 `run_cancelled` Trace 事件；
  - 回归单测 `test_client_disconnect_cancels_agent_cleans_sandbox_and_marks_sqlite_cancelled` 与 `test_cancelled_subprocess_kills_grandchild_and_unlocks_sandbox` 实测在真实 Uvicorn TCP 断连后 **<100ms** 完成全链路回收（槽位归零、沙盒删除、孙进程退出、SQLite 标 `cancelled`、Trace 落 `run_cancelled`）。

### [2026-12-08] sandbox/docker：公开验收与隐藏终审共用双模式沙盒

local 模式由宿主进程树执行 pytest。Docker 模式将仓库临时副本挂载到 `/workspace`，容器使用 `--network none`、`--read-only` 以及 CPU、内存和 PID 限额。公开验收通过后才注入 `hidden_tests/`，终审继续使用当前沙盒模式。

- 在只读根文件系统中，用 `-o cache_dir=/tmp/pytest_cache` 把 pytest 缓存放到容器 tmpfs，避免污染工作区。
- 命令超时或协程取消时，执行 `docker rm -f` 清理容器。集成测试检查网络不可达、配额生效、根目录只读、工作区没有 pytest 缓存，以及超时后没有沙盒容器残留。

### 2026-12-27　终态能读，为什么指定一次导出文件名后反而打不开了

旧 V1 的 `run.json` 可独立读取。指定 `--out-patch run.json.v2` 时，文件还不存在，普通的独占创建检查会允许写入。下一次加载按升级规则寻找同名旁路，发现的是 Git 补丁，读取因 JSON 解析失败而中止。原 V1 字节仍在，失败发生在读取旁路时。

现在在新任务执行前和恢复交付前同时检查补丁、清单两个解析后的目标。禁止占用原件、升级旁路、锁文件和它们的下级路径。验收既检查冲突请求被拒绝，也检查原件仍能读取、没有生成旁路或残缺交付，并用合法文件名再次导出。详见[补交与写回复验](../decisions/04-delivery.md)。

同一轮还保留了[干净安装缺资源](../decisions/01-installation.md)、[测试通过但候选内容发生变化](../decisions/03-candidate.md)、[漏收参数实例](../decisions/03-evidence.md)和[授权重试再次中断](../decisions/04-budget.md)的复现条件及取舍。

### 2026-12-27　拒绝验收后重启，为什么结论变了

一条已保存的真实回复先编辑再自测。允许这次自测，拒绝达到步数上限时的公开终验。分别在写完终态快照、发布完整补丁目录后立即终止进程。两次 SQLite 都还没有产物登记。重启能找回补丁，任务却失去了“拒绝”这个结论。

服务正常结束时根据原因区分拒绝、超时、环境错误。重启路径只看通过标志，丢掉了标志之外的信息。现在两条路径都从冻结交付读取同一份原因，使用同一个判定函数。补交付只登记原字节，不能借机重新取得授权。两处中断实测都恢复为 `denied`，已有两件文件的时间戳保持原样。另在进程内复验拒绝、超时和错误三种结果。

同轮还发现，进程强退会绕开临时目录的常规清理。新服务取得根锁后才按创建记录核对目录身份。标记丢失、同名替换和硬链接均拒绝清理并报告异常。能确认归属的工作副本和验收副本全部回收，保留检查点、原仓和已交付内容。详见[服务恢复和审批](../decisions/05-service.md)。

### 2026-12-27　两个独立的工作副本为什么能干扰彼此

并行重放限流题时，同一个输入在串行运行中成功，在并发运行中却因相邻目录已被回收而出现 Windows 文件不存在错误。收集探针确认，限流题没有自己的 pytest 配置，pytest 一直向上找到宿主的 pyproject.toml，甚至加载了外层的 conftest.py。只设置工作目录无法限制发现范围。

本地测试现在明确指定工作副本的配置、根目录和 conftest 搜索上界，缺少配置时使用独立临时配置。子进程只继承必要的系统环境，继续使用单独的临时和缓存目录。Click 自己的 pytest.ini 保持生效。并发复验五份限流题收集和四组共十二次真实补丁的公开与隐藏检查，结果稳定。受信任的本地程序仍可使用当前用户权限，处理不受信任仓库时应使用隔离环境。

另一次环境差异出现在 OpenAI 兼容 SDK。3.12 环境在等待模型槽时就检查了凭据，七条不需要发送请求的恢复测试因此失败。现在仅在拿到槽位并获准预留后创建客户端，凭据错误在标记已发之前释放预留。1.109.1 和 3.76.1 两个版本均验证了实例复用、关闭和拒绝再次使用。

### 2026-12-27　预算还有余额，页面为什么提示费用用完

在已安装版本上跑 Click 进度条题，37,321 个 Token 的已知估算约 0.00361 美元，另有约 0.01010 美元预留，合计明显低于 0.04 美元。账本已占满 12 个物理请求名额，保护事件明确记录 `request_limit`。页面沿用了旧的统计分组 `max_cost`，把这一组里的所有情况都解释成费用到顶。

现在保留历史分组，新增可选的 `limit_reason`。到限验收等待审批之前先持久化具体原因。重新打开旧任务时只认可相同归属、同一根任务与相同配置下可核对的主循环记录。如果没有证据，明确提示具体类别未记录。重开原 Click 库的隔离副本后，命令行和网页均能显示剩余物理请求次数不足，同一画面还保留公开检查通过、产物可取、目标文件已改变三项事实。

### 2026-12-27　补读事件后审批卡仍然不出现

浏览器拿到状态快照之后，服务又写入了事件。初版仍按整页取数，最后一页越过快照尾部，实时订阅从已经读到的序号继续，漏掉了本应触发状态更新的审批。现在只补到快照的尾序号，后续事件交给实时订阅触发重新同步。真实回环服务验证了浏览器离线期间新增超过 512 条事件、较早事件已清理、两个窗口并发决策以及恢复后重批。

### 2026-12-27　两个测试范围都通过，另一个公开要求仍会失败

在[盲测第 07 题](../../benchmarks_real/blind/v1/cases/07/case.json)，上游修复涉及三份实现。只取其中的 `schema.py` 和 `utils.py`，按同一基线导出补丁、校验清单、预演并应用。默认公开检查和隔离隐藏检查都过了，逐项执行时 `tuple`、`nested` 都失败。把组合换成 `fields.py` 和 `utils.py`，两项都能核实，公开和隐藏检查却都失败。

这两个版本的候选摘要分别以 `8617ae6cc4` 和 `361c7fee90` 开头。判断是否可交付时需要在同一个终态候选上核对所有检查范围，不能把两次运行各自通过的部分拼在一起。这里用的是上游真实修复的文件子集，没有模型参与，不能拿来估算策略的错交率。

### 2026-12-27　批准后多存一次检查点，工具没启动却像是消费了确认

在同一代任务里批准公开测试，派发前做一次普通保存。旧实现把批准序号提前交给检查点。保存后快照里的控制序号从 0 变成 1，数据库仍为 0。真正派发时，版本核对正确拒绝了旧授权，测试一次也没有启动。重启时数据库看到这条审批仍是已批准、未领取，无法按快照确认消费，任务变成了错误状态。

[六个新增检查](../../tests/test_approval_drift.py)中的候选漂移后保存、序号改变、批准后取消再保存这三个场景都能在旧实现复现。另有[真实客户端排队时断开 v1 连接](../../tests/test_disconnect_scope.py)的回收测试。修复把序号先留在一次性凭据中，等[领取动作](../../src/agent_harness/server/approvals.py)成功再登记，执行结果落盘后才确认。重新测试时，尚未派发的操作保持序号 0，重启废止旧审批。已派发、结果未知的情况需要先核对。没有改快照或数据库格式，已处于错误终态的旧记录不会自动重写。

### 2026-12-27　同一套终审材料在另一份源码目录里全报漂移

同一份旧诊断套件拿到 LF 和 CRLF 两个源码目录核对，最初前者通过，后者 20 题全部报终审原件有变化。问题出在校验器把当前源码检出的字节和当时实际执行的测试直接比较。现在只对登记的 [public-v2 文本](../../scripts/frozen_replay.py)按发布时的规范核对。运行和回执仍绑定真实文件的原始字节，两份源码目录现在都能读回同一份材料。[交叉检查](../../tests/test_frozen_score.py)还核对替换为另一题的终审文件时不能通过。

### 2026-12-27　子进程停止后，为什么还能查到它的 PID

用同一份仓库和依赖运行 Linux 进程取消、超时与断连测试。让 Python 直接做容器内的 PID 1 时，三项都失败。测试结束 350 毫秒后，三个孙进程在 `/proc` 里的状态都是 `Z`，父进程号都是 1。它们已经退出，仍在等待父进程回收。只给运行测试的外层容器加 [`--init`](https://docs.docker.com/engine/containers/multi-service_container/)，三项全部通过，复查没有残留进程。把服务或测试宿主放进容器时，应确保 PID 1 能回收被托管的子进程。这里的条件与单项评测用的断网沙盒是两回事。

另一次繁忙时的全套测试在 [`grandchild_pid is not None`](../../tests/test_sandbox_and_tools.py) 处失败。1.5 秒超时前没观察到 PID 文件，不能判定孙进程已启动。这和有 PID 却未回收需要分别排查。两条断言、超时时间和回收检查都保留。

### 2026-12-27　Linux 上也要检查 Windows 保留名

在 Python 3.13.15 上运行预检时，路径校验出现 30,918 条弃用警告。将弃用警告当作错误重跑[盲测集测试](../../tests/test_blind_suite.py)，原有九项中八项失败。[旧的路径检查](https://docs.python.org/3.13/library/pathlib.html#pathlib.PurePath.is_reserved)已弃用。归档可能在另一台机器上还原，按当前操作系统检查会漏掉 Windows 的设备名。现在[导出器](../../scripts/blind_git.py)在有对应接口时调用 `ntpath.isreserved`，Python 3.11 和 3.12 仍使用 `PureWindowsPath`。增加真实文件路径派生的设备名、尾点和尾空格检查后，十项均通过。Windows 重新从 Git 对象装配 24 题，553 个文件与原装配逐字节一致。

### 2026-12-27　同一批旧题逐文件核对正确，搬到 Linux 却报“验收集已改变”

只带公开归档时，Linux 测试跳过了三个需要完整装配的用例。挂入已经在 Windows 上核验的完整材料后，盲测两项通过，旧题的 160 个分配在读取整套摘要时被拒绝。相同的 2,627 个文件中没有大小写冲突，两个系统按原生路径排序却有 1,160 个位置不同。第一处差异就出在 `LICENSE` 和 `acceptance/test_public.py` 的先后。反过来，旧版 Windows 也拒绝了按 POSIX 顺序生成的摘要。

[修正](../../scripts/closeout_suite.py)后，新建归档统一按 POSIX 路径组件排序。兼容旧档时用同一批文件摘要核对两种历史顺序，每个文件只读一次，保留原始相对路径和文件字节。直接对带斜杠的字符串排序也不可靠，例如 `blind/` 的内容和同级文件 `blind.md` 的相对位置会变。[四项回归](../../tests/test_frozen_suite.py)覆盖这些差异。

修正后的 Linux 主机在同一份材料上三项全过。Windows 分别装入两种历史顺序和倒序新建的副本，每次都能识别全部 20 题。再在四份独立副本上只改行尾、只改文件名大小写、改名、去掉一个文件，两种历史摘要对四份副本的八次检验全部拒绝。原归档未改写。

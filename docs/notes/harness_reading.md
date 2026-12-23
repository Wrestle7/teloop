# 开源 Agent Harness 源码对照笔记（`harness_reading.md`）

> 本文件基于真实源码走读，按 **它怎么做 / 我怎么做 / 为什么不同** 结构对照业界代表性 Coding Agent 与 `teloop` 的核心架构取舍，作为面试系统设计追问的一手素材。

---

## 一、`mini-swe-agent`（`SWE-agent/mini-swe-agent`）源码对照

> 走读版本：GitHub `SWE-agent/mini-swe-agent` 主分支（核心代码位于 `src/minisweagent/`）。

### 1. 主链路 11 步位置地图（对照 `teloop`）

| 链路环节 | `mini-swe-agent` 文件位置 | `teloop` 文件位置 |
|---|---|---|
| 1. CLI 入口与配置合并 | `src/minisweagent/run/mini.py` + `config/default.yaml` | `src/agent_harness/cli.py` + `config.py` |
| 2. 用户输入与模板拼装 | `agents/default.py`（Jinja2 `system_template` / `instance_template`） | `loop/engine.py`（`DEFAULT_SYSTEM_PROMPT` + `messages`） |
| 3. 上下文裁剪与瘦身 | `config/default.yaml`（Jinja2 `observation_template` 单条 10K 头尾截断） | `context/manager.py`（40%/60% 头尾截断 + 可开关 Observation Masking） |
| 4. LLM 调用与退避重试 | `models/litellm_model.py` + `models/utils/retry.py` | `loop/llm.py`（薄协议 `LLMClient`）+ `loop/errors.py`（分类退避） |
| 5. 工具定义与入参解析 | `models/utils/actions_toolcall.py`（仅 1 个 `bash` 工具） | `tools/builtin.py` + `tools/registry.py`（4 个 Pydantic 工具） |
| 6. 权限与人工确认 | `agents/interactive.py`（`human`/`confirm`/`yolo` + 正则白名单） | `tools/permissions.py`（只读/写入/高危三级 + Fail-Closed + `write_guard`） |
| 7. 沙盒与命令执行 | `environments/local.py`（本地 `shell=True`）或 `environments/docker.py` | `sandbox/workspace.py`（临时副本 + 白名单）+ `sandbox/process.py` |
| 8. 超时进程清理 | `environments/local.py:_run()`（POSIX `killpg`，Windows 仅 `kill()`） | `sandbox/process.py:kill_process_tree()`（Windows `taskkill /F /T` + POSIX `killpg`） |
| 9. 结果回填与格式纠错 | `agents/default.py` 捕获 `FormatError` 并追加纠错提示（带连续上限） | `tools/registry.py` 返回 `ToolResult(ok=False)` + `engine.py` 连续校验熔断 |
| 10. 完成判断 | `environments/local.py:_check_finished()`（打印暗号 `COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`） | `loop/verifier.py`（独立全量 `pytest` + 前后双次 SHA-256 防作弊） |
| 11. 轨迹落盘（Trace） | `agents/default.py:save()`（每步整份 `.traj.json` 覆盖写入） | `trace.py:JsonlTraceWriter`（每事件单行 JSONL 追加 + 立即 `flush`） |

---

### 2. 核心设计差异对照（它怎么做 / 我怎么做 / 为什么不同）

#### 差异 1：工具哲学——“Only Bash” vs “4 个 Pydantic 受控工具”
- **它怎么做**：在 `models/utils/actions_toolcall.py` 中只暴露 **1 个 `bash` 工具**（参数只有 `command: str`），读文件靠 `nl`/`sed`，改文件靠 `sed`/`cat <<'EOF'`，跑测试也走 `bash`；本地执行直接 `subprocess.Popen(command, shell=True)`。
- **我怎么做**：收窄工具面为 4 个强类型 Pydantic 工具（`read_file` / `grep` / `edit_file` / `run_pytest`），不开放万能 `shell`；文件操作强制过 `SandboxWorkspace.resolve_path()` 路径白名单，`edit_file` 用唯一片段替换并配写超时状态探针，`run_pytest` 固定 `sys.executable -m pytest` 禁止拼接任意命令。
- **为什么不同**：`mini-swe-agent` 面向 SWE-bench 研究评测，默认运行在 Linux **Docker 容器**里，依赖容器兜底所以可以放开万能 `bash` 换取最大灵活度与极简代码量；而 `teloop` v1 直接在 Windows 宿主机本地运行，没有内核级容器隔离，必须靠**最小权限工具面 + 临时目录副本 + 路径白名单**来守住安全底线。

#### 差异 2：主循环控制流与熔断——“异常驱动 + `role="exit"`” vs “显式状态机 `StopReason`”
- **它怎么做**：`agents/default.py` 用继承自 `InterruptAgentFlow` 的异常族（`FormatError`、`LimitsExceeded`、`TimeExceeded`、`Submitted`）统一中断 `step()`，往 `self.messages` 追加一条 `{"role": "exit", ...}` 伪消息，循环末尾检查 `self.messages[-1]["role"] == "exit"` 退出；内置步数、费用、总耗时、连续格式错（默认 3 次）熔断，但**默认没有重复调用鬼打墙检测**。
- **我怎么做**：`loop/engine.py` 用显式终态枚举 `StopReason`（`COMPLETED` / `VERIFIER_FAILED` / `MAX_STEPS` / `MAX_COST` / `LOOP_DETECTED` / `VALIDATION_EXHAUSTED` / `ERROR`）驱动主循环；除了步数/费用/连续校验错外，还增加了**JSON 键排序归一化后的连续重复指纹检测（`LOOP_DETECTED`）**，在执行第 3 次冗余调用前提前刹车。
- **为什么不同**：异常驱动让 `mini-swe-agent` 的主循环压到了极致的 ~30 行，非常利于科研论文快速魔改；但显式 `StopReason` + 独立 `BudgetState` 更利于工程侧做离线评测归因（一眼分清“步数不够”还是“重复空转”还是“作弊被拦”），也避免把控制信号混进发给 LLM 的 `messages` 列表。

#### 差异 3：完成判定与防作弊——“模型喊暗号交卷” vs “闭环内独立 `pytest` + SHA-256 双核验”
- **它怎么做**：`environments/local.py:_check_finished()` 只要看到命令输出首行是 `COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` 且返回码为 0，就抛 `Submitted` 结束任务；真正判断修没修好完全推迟到离线 SWE-bench 评测容器注入隐藏测试集时再跑。
- **我怎么做**：在 `loop/verifier.py` 中把验收前置进 Agent 闭环——模型想交卷时，系统独立校验开局拍下的测试文件 **SHA-256 指纹快照（运行前+运行后双查）**，并独立跑全量 `pytest`（注入 `PYTHONDONTWRITEBYTECODE=1` 防 `.pyc` 缓存碰撞）；未通过就打回继续修，检测到篡改测试直接 `VERIFIER_FAILED`。
- **为什么不同**：`mini-swe-agent` 的定位是“提交最终 `git diff` 给外部基准评委打分”，因此把验证与 Agent 解耦；而面向实战修 Bug 场景，如果不把客观测试验收放进循环内，模型经常“嘴上宣称修好”提前退出（假完成）。同时我们也清楚：SHA-256 只能防篡改现有测试，防硬编码凑用例仍需评测层“公开/隐藏测试分离”（SWE-bench 的强项）。

#### 差异 4：上下文管理、Windows 进程清理与 Trace 落盘细节
- **单条截断 vs 历史折叠**：两者都不约而同采用了**头尾截断**（`mini-swe-agent` 在 `config/default.yaml` 里按 10,000 字符 50%/50% 截断；我们按 8,000 字符 40%/60% 略偏重 `pytest` 尾部报错）。但 `mini-swe-agent` 默认不做历史旧输出折叠；我们新增了可开关的 **Observation Masking**（保留最近 2 条、绝不删 `tool_call_id`），用于定量评测省 Token 收益。
- **Windows 进程树强杀**：`mini-swe-agent` 的 `environments/local.py:89` 写的是 `os.killpg(...) if os.name == "posix" else process.kill()`——**在 Windows 上超时只杀父进程，会漏杀孙进程**；我们的 `sandbox/process.py` 在 Windows 下调用 `taskkill /F /T /PID` 端掉整棵进程树，并用实测单测验证孙进程确已退出。
- **权限默认安全（Fail-Open vs Fail-Closed）**：`mini-swe-agent` 的 `InteractiveAgent` 确认命令时直接按回车（`""`）即放行；我们的 `InteractivePermissionPolicy` 遵循 `[y/N]` 回车/EOF/超时一律默认拒绝（Fail-Closed）。
- **Trace 落盘可靠性**：`mini-swe-agent` 每步用 `path.write_text(json.dumps(data))` 整份覆盖重写 `.traj.json`；我们用 `JsonlTraceWriter` 按事件单行追加并立即 `flush`，避免写大文件半途崩溃损坏整个轨迹。

---

### 3. 一句话面试收口总结

> “我走读过 `mini-swe-agent` 源码：它的核心哲学是靠 Docker 强隔离 + 单一 `bash` 工具 + 异常驱动把主循环压到极简；而我的 `teloop` 面向本地可控工程落地，做了 4 处有意识的差异设计——收窄为 4 个强类型 Pydantic 工具配沙盒路径白名单、补齐 Windows 进程树 `taskkill /T` 强杀、在闭环内前置独立 `pytest` + SHA-256 防篡改验收，以及用可开关的 Observation Masking 和追加式 JSONL Trace 提升成本可控性与可观测性。”

---

## 二、`Gemini CLI`（`google-gemini/gemini-cli`）真实上游源码对照

> 走读版本：GitHub `google-gemini/gemini-cli` `main` 分支（TypeScript，核心模块位于 `packages/core/src/`，聚焦 **权限引擎 / 上下文压缩 / 会话持久化** 三大工业级机制）。

### 1. 主链路位置地图（对照 `teloop` v2）

| 核心机制 | `Gemini CLI` 真实源码路径 | `teloop` v2 对应路径 |
|---|---|---|
| 权限策略引擎 | `packages/core/src/policy/policy-engine.ts`（`PolicyEngine.checkInternal`） | `src/agent_harness/tools/permissions.py` + `loop/verifier.py` |
| 上下文瘦身/压缩 | `packages/core/src/context/chatCompressionService.ts`（`ChatCompressionService.compress`） | `src/agent_harness/context/manager.py`（头尾截断 + 工作集感知折叠） |
| 会话持久化/日志 | `packages/core/src/services/chatRecordingService.ts`（`ChatRecordingService`） | `src/agent_harness/trace.py`（JSONL）+ `server/storage.py`（SQLite） |
| 工具路由与校验 | `packages/core/src/tools/` + `policy/stable-stringify.ts` | `src/agent_harness/tools/registry.py`（Pydantic + 30→12 工具裁剪） |
| 生命周期钩子 | `PreCompress` / `SafetyCheckerRule` / `HookCheckerRule` | `write_guard`、`on_event` 回调、`PytestCompletionVerifier` |

### 2. 三大核心机制深度对照（它怎么做 / 我怎么做 / 为什么不同）

#### 对照 1：权限控制——“声明式优先级规则引擎 + 参数正则/Shell 拆分” vs “三级权限门控 + 沙盒硬隔离”
- **它怎么做**（`packages/core/src/policy/policy-engine.ts:864-955`）：
  - `PolicyEngine` 不把权限写死在代码枚举里，而是支持从 TOML/JSON 加载按优先级排序的 `PolicyRule`（`ALLOW` / `DENY` / `ASK_USER`）、`SafetyCheckerRule` 和 `HookCheckerRule`；
  - 匹配前先用 `stableStringify(toolCall.args)` 做确定性 JSON 序列化（与我们 `_canonicalize_call` 思路一致），同时识别 MCP 工具的 `_serverName` 来源（防止外部 MCP Server 越权），并对 `SHELL_TOOL_NAMES` 拆解复合命令再逐条核验。
- **我怎么做**（`tools/permissions.py` + `sandbox/workspace.py`）：
  - 工具面收窄为受控集合（无开放式万能 shell），按 `READ_ONLY / WORKSPACE_WRITE / HIGH_RISK` 三级门控，配合 Fail-Closed（回车/EOF/超时默认拒绝）、临时副本沙盒与 `write_guard` 归一化禁改测试。
- **为什么不同**：`Gemini CLI` 面向开发者的真实本机工作目录，必须开放万能 Shell 和第三方 MCP 生态，因此需要极精细的声明式策略与命令级解析；而 `teloop` 聚焦“自主修 Bug + 自动化评测”，靠**临时副本沙盒 + 最小工具集 + HTTP 白名单目录**从结构上大幅压缩攻击面，代码轻量得多。

#### 对照 2：上下文压缩——“双阶段（工具免折白名单 + 50% 阈值触发 LLM 摘要）” vs “工作集感知 Observation Masking”
- **它怎么做**（`packages/core/src/context/chatCompressionService.ts:45-66, 367-388, 621-665`）：
  - **惊人的工程共识**：它在文件开头专门定义了 `RETRIEVAL_TOOL_NAMES_EXEMPT_FROM_COLLAPSE`（含 `read_file`、`grep`、`glob`、`search_file_content` 等）与 `RECENT_TURNS_PROTECTED = 3`——明确注释**检索类工具输出对多步推理至关重要，不得盲目折叠成碎片**！这和我们在 12 题 A/B 中撞出 0/6 坍塌后独立演进出的“工作集感知折叠（保护活跃 `read_file`）”完全殊途同归！
  - 在更高层级，当 Token 超过模型上限的 **`DEFAULT_COMPRESSION_TOKEN_THRESHOLD = 0.5`**（50%）时，通过 `findCompressSplitPoint()` 保留最近 **`COMPRESSION_PRESERVE_THRESHOLD = 0.3`**（30%）原文，把更早的对话发给模型生成结构化摘要，且压缩前触发 `PreCompress` Hook、失败时带 `hasFailedCompressionAttempt` 防死循环回退。
- **我怎么做**（`context/manager.py`）：
  - 单条 40%/60% 头尾截断 + 零额外 LLM 调用的 Observation Masking（`keep_recent_tool_messages` + `protect_unique_read_files=6` 工作集保护）+ 尾部临时钉住最新 `PlanState` 白板。
- **为什么不同**：`Gemini CLI` 面向动辄几十万 Token、持续数小时的人机交互大长会话，单靠折叠不够，必须靠 50% 阈值触发 LLM 摘要换取近无限续航；而 Coding Bug-Fix 任务通常在 5–25 步内收敛，LLM 摘要既增加延迟又可能把行号/精确缩进吃掉，因此零延迟的**工作集感知折叠**更贴合我们的短中程高确定性场景（同时我们在 20 题评测里也已发现：后续可借鉴它的 `0.5` 阈值思想，升级为“上下文超 20K 字符才触发折叠”以消除短任务额外重读）。

#### 对照 3：会话保存——“从整份 `.json` 演进为追加式 `.jsonl` + `$set` 增量补丁 + `WeakRef` 缓存” vs “JSONL Trace + SQLite 运行元数据”
- **它怎么做**（`packages/core/src/services/chatRecordingService.ts:685-770`）：
  - 早期曾保存为整份 `.json`，在长会话里每次重写磁盘 I/O 极重；新版主动迁移为**追加式 `.jsonl`**（`session-xxx.jsonl`），把每条消息、思考过程、Token 统计按行追加，并用 `{ $set: { memoryScratchpad: ... } }` 做增量字段补丁，同时在内存里用 `WeakRef` 缓存完整会话、超长时淘汰旧消息防 OOM。
- **我怎么做**（`trace.py` + `server/storage.py`）：
  - 运行轨迹用 `JsonlTraceWriter` 按事件单行追加 + 立即 `flush`（防中途崩溃损坏轨迹），同时在 FastAPI 服务层配一层轻量 `aiosqlite`（WAL 模式）只存 `runs` 索引表，支撑 `/api/v1/runs` 秒级检索与断连 `cancelled` 状态追踪。
- **为什么不同**：`Gemini CLI` 是本地重客户端，核心诉求是“关闭终端后随时恢复完整多轮对话和界面回放”，所以会话文件本身既是日志又是状态源；我们的服务端把**细粒度审计流（JSONL Trace）**和**结构化查询索引（SQLite）**职责分离，更利于批量评测归因与 Web API 分页查询。

---

## 三、`Claude Code`（`@anthropic-ai/claude-code`）官方公开架构对照

> 说明：与开源的 `mini-swe-agent`、`Gemini CLI` 不同，`Claude Code` 以闭源打包 CLI 发布；本节严格依据 Anthropic 官方文档（`docs.anthropic.com` Claude Code 权限/Hooks/压缩/会话规范）整理，不臆测未公开源码细节。

### 1. 三大机制对照（它怎么做 / 我怎么做 / 为什么不同）

| 机制维度 | `Claude Code`（官方公开设计） | `teloop` v2 | 核心差异与启示 |
|---|---|---|---|
| **权限与确定性护栏** | 4 层配置优先级（Managed → CLI → Local → Shared → User）；规则严格按 **`deny → ask → allow`** 顺序命中（`deny` 不可被更窄的 `allow` 穿透）；并提供脱离 Prompt 的确定性生命周期 **Hooks**（`PreToolUse` / `PostToolUse` / `Stop`） | `PermissionLevel` 三级门控 + Fail-Closed + `write_guard` 事前禁改测试 + `PytestCompletionVerifier` 事后 SHA-256 验收 + HTTP 仓库白名单 403 | 两者核心思想高度一致：**绝不把安全底线寄托在模型听话（Prompt）上，必须靠确定性代码层（Hook / Guard）强制拦截**。`Claude Code` 的 `deny > ask > allow` 不可穿透原则值得后续引入更复杂规则引擎时直接复用。 |
| **上下文压缩与记忆** | 支持可配置的 **`autoCompactThreshold`**（如 80%）与手动 `/compact` 触发摘要压缩；配合分层 **`CLAUDE.md`** 规则文件与隔离上下文的 **Subagent** 探索代码 | `AGENTS.md` / `.agent_rules.md` 限额规则 + JSONL 历史失败经验（跨主题冲突检测 + `suppress` 屏蔽）+ 工作集感知折叠 + 尾部钉住 `PlanState` | 我们的 `AGENTS.md` 对标其项目级 `CLAUDE.md`；不同在于我们在记忆层显式补上了**跨项目冲突记忆拦截与不可信数据隔离**（防脏记忆与提示词注入），而 Subagent 上下文隔离已列入待办池下一步。 |
| **会话保存与恢复** | 自动将完整对话轨迹持续追加落盘至 `~/.claude/projects/<project>/<session>.jsonl`，支持 `claude --continue` / `--resume` 随时无缝恢复上下文 | `traces/<run_id>.jsonl` 追加落盘 + `SQLite`（`runs` 表）存服务运行索引，支持 REST 查询历史、成本与断连状态 | 工业级 CLI 统一收敛到 **JSONL 追加写** 这一事实标准（抗崩溃 + 低写放大）；我们目前聚焦单次任务闭环与服务化可观测，暂未做跨进程恢复中途 `messages`。 |

---

## 四、四方全景对照表（面试系统设计速查）

| 对比维度 | `mini-swe-agent` | `Gemini CLI` | `Claude Code` | `teloop` (v2) |
|---|---|---|---|---|
| **定位** | 科研评测极简脚本 | 开源生产级本地 CLI | 商业生产级本地 CLI | 零框架自研可控 Harness + 服务化 + 评测闭环 |
| **工具面** | 单一 `bash` | 全功能工具 + Shell + MCP | 全功能工具 + Shell + MCP | 5 核心 Pydantic 工具 + `stdio` MCP + 30→12 按需路由 |
| **权限与安全** | `confirm/yolo` + Docker | `PolicyEngine` 优先级规则 + `SafetyChecker` | `deny→ask→allow` + 确定性 Hooks | 三级门控 Fail-Closed + 副本沙盒 + 进程树强杀 + HTTP 白名单 |
| **上下文管理** | 10K 单条头尾截断 | 检索类工具免折 + 50% 阈值 LLM 摘要 | `autoCompactThreshold` + `/compact` + Subagent | 40%/60% 截断 + 工作集感知折叠 + 尾钉 `Plan` 白板 |
| **完成与评测** | 暗号退出 + 外部容器评测 | 交互式用户验收 | 交互式验收 + `Stop` Hook | 闭环内 SHA-256/`pytest` + 20 题 SWE-bench `hidden_tests/` + 4 路并发 |
| **持久化格式** | 每步整份重写 `.traj.json` | 演进为追加 `.jsonl` + `$set` 增量 | 追加 `.jsonl`（支持 `--resume`） | 追加 `.jsonl` Trace + 异步 `SQLite` 运行索引 + SSE 断连清理 |

### 一句话面试收口总结（串联三家开源/业界方案）

> “我对照过 `mini-swe-agent`、`Gemini CLI` 源码和 `Claude Code` 官方架构，发现工业界在三个关键点上高度收敛：**① 轨迹持久化全部从整份 JSON 演进为追加式 JSONL；② 安全底线绝不靠 Prompt 劝说，必须靠确定性拦截（Hooks / PolicyEngine / 我们的 `write_guard`+SHA-256）；③ 检索类工具（如 `read_file`）不能盲目按条数折叠——`Gemini CLI` 的 `RETRIEVAL_TOOL_NAMES_EXEMPT_FROM_COLLAPSE` 正好印证了我们在 12 题 A/B 实测里踩出 0/6 抖动后独立总结出的工作集感知折叠方案。**”

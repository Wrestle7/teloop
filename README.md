# teloop

> 基于原生 `Python 3.11 + Pydantic v2 + asyncio` 自研的 Coding Agent 执行框架与评测实验室（不依赖编排框架）。支持隔离沙盒与安全补丁交付、评测/开发双模式、断点续跑、上下文互补保留、收尾证据核对、真实开源仓库基准测试、stdio MCP 与 FastAPI SSE Web 控制台。

[运行、审批与交付手册](docs/agent_workflow.md) · [分阶段选型与实测](docs/decisions/README.md) · [故障验收与 Click 演示](docs/decisions/08-acceptance.md) · [设计取舍与实验决策](docs/design_decisions.md) · [20 题上游仓库实验报告](benchmarks_real/results/20261214/REPORT.md) · [停止条件与双模型探针](benchmarks_real/results/20261215/REPORT.md) · [收尾策略 24 趟对照](benchmarks_real/results/20261215-closeout/REPORT.md) · [首次编辑检查配对](benchmarks_real/results/20261215-coverage/REPORT.md)

**测试通用任务。** [30 道开发题](benchmarks_general/v1/README.md)包含 24 道非编程任务和 6 道跨模块修复题。每题自带材料、交付模板、参考解和独立验收。另有[两套留出评测与使用说明](benchmarks_general/README.md)，用于把调试和最终评估分开。

**先试同机托管。** 用 Python 3.11+ 在源码根目录安装并启动服务，另开一个终端配对。以下步骤不发起模型请求。

```powershell
python -m pip install ".[service]"
teloop serve --managed --repo "ini=benchmarks/task_02_ini_parser" --provider deepseek --model deepseek-flash
```

在同一目录、同一 Python 环境的第二个终端运行 `teloop managed pair`，打开[本机控制台](http://127.0.0.1:8000)，输入一次性配对码。页面关闭后，托管任务仍由服务执行。创建任务前按[手册](docs/agent_workflow.md#6-同机托管与网页审批)核对仓库、沙盒和授权范围。模型密钥由服务进程读取，若刚补填 `DEEPSEEK_API_KEY`，先重启服务。只复算历史数据可直接看[第 5 节](#5-快速复现与离线核验)。

---

## 1. 一览：核心工程能力与真实开源仓库结果

以下结果来自历史实验。项目在 3 个真实开源 Python 仓库（`more-itertools`、`click`、`packaging`）上固定了 **20 个上游第一父提交**（10 道关联独立 Issue，10 道来自 PR，题面不提供源码路径，见 [SOURCES.md](benchmarks_real/SOURCES.md)），与原有 20 道自建小型任务分开计分。历史统计附带脱敏归档，可零密钥离线复算。

本轮把这 20 题用于诊断，另从 5 个仓库冻结 [24 道确认题](docs/decisions/08-freeze.md)，单文件与跨文件各 12 题。新主指标要求正常交卷、非空补丁可从原始基线回放、公开检查、必验项和独立隐藏测试全部通过。参考修复和零发送预演只验证评测流程。尚无新批次的正式模型效果结论，双路调查和变更复核均需显式开启。

### 1.1 上下文互补保留对照（20 道真实开源仓库题，同版本 DeepSeek）

| 上下文策略（`benchmarks_real/results/20261214`） | 公开通过 | 公开+隐藏双测通过 | 正常交付（`completed`） | 全程零编辑 | 总 Tokens | 单次双测通过成本 |
|---|---:|---:|---:|---:|---:|---:|
| 关闭折叠（全量历史） | 14/20 | 11/20 | 9/20 | 3 | 6,165,402 | 560,491 |
| 紧凑折叠（仅近期窗口 + 工作集） | 2/20 | 1/20 | 1/20 | 15 | 1,287,833 | 1,287,833 |
| **补充保留互补片段（默认 `64,000` 字符软预算）** | **16/20** | **12/20** | **8/20** | **1** | **4,889,671（-20.7%）** | **407,473** |

> 关键发现：紧凑折叠虽然单趟最便宜，但把多文件上下文挤掉后导致 15/20 陷入重复读取零编辑，单位成功成本反而最高；补充保留策略降低 20.7% 总用量，但与全量组 15 题平局（3 胜 2 负）、正常交付少 1 题，说明不应仅凭单批通过率差异宣称绝对胜出。

### 1.2 同模型、同 5 个 MCP 工具的主流 Coding Agent 对照（20 道真实仓库题）

统一使用 `deepseek-chat`（温度 0、最多 25 次请求）、相同题面、经 MCP 提供的同一组 5 个仓库工具与同一断网 Docker 双测验收（注：受限工具协议会改变外部客户端的默认工作流，仅用于观察行为差异，不代表各产品默认体验排名；详见 [design_decisions.md](docs/design_decisions.md#10-同模型同工具下的主流-coding-agent-对照)）：

| 客户端 | 公开+隐藏双测通过 | 模型请求数 | 总 Tokens | 自测调用数 | 末次编辑后自测绿但终验失败 |
|---|---:|---:|---:|---:|---:|
| **teloop（本项目）** | **13/20** | 311 | 4,861,123 | 74 | 4 |
| **Kimi Code CLI 2.10.0** | **14/20** | 276 | 7,330,565 | 34 | 3 |
| **OpenCode 1.18.32** | **13/20** | 299 | 5,093,642 | 33 | 2 |

### 1.3 五项关键实证结论

- **补丁交付与隔离回放**：跨 15 组共 450 趟真实实验产出的 **372 份非空补丁**，在独立干净副本中重放应用与双测核验 **372/372** 结论一致（含稳定复现的失败）；编辑工具记录首次成功写入前的字节基线，写回时保留用户原有的未提交修改与暂存区（[patch.py](src/agent_harness/sandbox/patch.py)）。
- **为什么不能“公开测试一绿就自动停”**：在历史 60 趟运行（90 个中间代码版本）上做离线逐版本重放，每次编辑后公开通过即强制停机会把双测通过数从 **24/60 降到 21/60**（提前掐断第 01 题哈希补修与第 11 题状态恢复）。后续 24 趟收尾对照与 10 题首次编辑配对进一步证实“检查覆盖什么边界”比“何时触发检查”更具决定性，因此收尾与提前检查开关均默认关闭（[completion.py](src/agent_harness/loop/completion.py)）。
- **半程行动提醒与可见行区间判重**：25 步预算过半仍无成功编辑时温和提醒聚焦，使 `01–16` 题双测从 `23/48 → 33/48`（零编辑 `9 → 1`），新增 `17–20` 题从 `6/12 → 9/12`；改用 $O(H+L)$ 差分数组按**实际可见连续行段**判定半页重叠重读后，小型难题 `09/10/12` 从 `3/9 → 7/9`（[engine.py](src/agent_harness/loop/engine.py)）。
- **断点续跑与事故恢复**：[checkpoint.py](src/agent_harness/loop/checkpoint.py) 用 `FileLock` + `os.replace` 原子持久化 `pending/ready/finished` 状态并绑定源仓摘要哈希；真实两次进程退出演练（[resume.json](benchmarks_real/results/20261214/resume.json)）复用第 4 步已落盘响应零重复请求（`13,966 → 13,966 → 57,133` tokens）并完成交付。
- **审慎对待可选扩展（默认关闭）**：AST 图检索将 20 题离线前三召回率从 `57.5%` 提至 `82.5%`，但在线端到端收益有限；只读探索子任务配来源校验引用（[evidence.py](src/agent_harness/loop/evidence.py)）较自由摘要明显止跌（`6/9` vs `2/9`），但相对纯图检索（`5/9`）增加成本且少 1 次正常交付；记忆与技能消融亦未呈现跨题稳定提分，均保留为显式可选开关。

---

## 2. 系统全链路架构

```mermaid
flowchart LR
    subgraph Entry["1. 多入口接入"]
        CLI["CLI · run / eval"]
        Web["Web 控制台"]
        Web -->|"v1 · 断连取消"| API["FastAPI + SSE"]
        Web -->|"v2 · 配对后管理"| Service["托管服务<br/>SQLite · 审批 / 续跑 / 交付"]
        Client["teloop managed"] --> Service
        CLI --> Core["RunSpec / open_run"]
        API --> Core
        Service --> Core
    end

    Core --> SB["2. 隔离工作副本 + 模式隔离<br/>local / Docker(--network none --read-only)<br/>Eval(护测试) vs Dev(create_file / 限定命令)"]
    SB --> PREP["3. 上下文与可选调查<br/>项目规则和经验 / AST 图 / 单助手或双路只读 / Skills"]
    PREP --> CTX["4. ContextManager<br/>40/60 头尾截断 + 互补片段保留(64k) + 尾钉 Plan"]
    CTX --> LLM["5. LLMClient (OpenAI 兼容)<br/>DeepSeek / Qwen / 豆包 · 分类退避重试 · cached_tokens"]
    LLM -->|"有 tool_calls"| GUARD["6. 护栏与循环熔断<br/>预算 / 差分数组可见区间重读 / 半程提醒 / 重复测试签名"]
    GUARD --> REG["7. ToolRegistry & Permissions<br/>Pydantic 校验 / Top-K 菜单裁剪 / 原子写 / stdio MCP"]
    REG --> EXEC["8. 执行与检查点<br/>进程树清理 & Docker force-rm · FileLock Checkpoint"]
    EXEC --> CTX
    EXEC -->|"显式启用且通过自测与公开检查"| REVIEW["只读变更复核"]
    REVIEW --> CTX
    LLM -->|"无 tool_calls"| VER["9. CompletionController & Verifier<br/>invalid_submission 拦截 · SHA-256 + pytest · 可选需求证据"]
    VER -->|"未通过"| CTX
    VER -->|"通过 / 到限"| OUT["10. 交付与终审<br/>patch.py 净差异 + .patch.json 预演写回<br/>eval 注入 hidden_tests/ 独立终审"]
```

> **入口怎么选**　一次性修改用 `teloop run`，本地检查点配合 `--resume` 恢复。旧版 `serve` 的 v1 执行流断开会取消任务。需要关闭页面、跨终端审批、找回历史尝试或下载补丁时，用 `serve --managed` 登记仓库，浏览器和 `teloop managed` 共用同一任务。下图保留早期 v1 界面。当前流程见[托管控制台实测](docs/decisions/07-console.md)。

![Web 控制台实跑截图（Docker 沙盒 + 逐行红绿 Diff + 折叠统计 + SQLite 历史）](docs/assets/web-console-demo.png)

---

## 3. 核心模块速览

- **共用运行内核**　CLI、Web 与评测入口通过 [RunSpec](src/agent_harness/runtime/) 装配沙盒、工具和权限。主 Agent 负责编辑。可选的双路调查和独立变更复核只读，和主循环共享逻辑步数、物理请求与费用预算。依赖分组见 [pyproject.toml](pyproject.toml)。
- **隔离沙盒与安全交付**：
  - 每次运行复制仓库至临时工作副本（物理过滤 `.git`、`.env*`、`hidden_tests/`、`runs/`、符号链接与 Windows 重解析点）；
  - `edit_file` 采用临时文件 + `asyncio.shield` + `os.replace` 原子提交并保留混合换行符，超时后先经状态探针确认是否已落盘再决定下一步；`create_file` 采用 `os.link` 独占新建绝不覆盖；
  - `local` 模式超时/取消强杀完整进程树并注入 `PYTHONDONTWRITEBYTECODE=1`（根治 1 秒内等长修改撞 `.pyc` 缓存）；`docker` 模式使用断网、只读根文件系统、1 CPU / 512 MiB / 64 PID 硬限额，超时强制移除容器；
  - `apply-patch` 默认先做摘要核对与独立副本预演，确认无基线冲突后显式加 `--write` 才写回用户工作区。
- **可观测与可复现评测**：
  - JSONL Trace 单行即时 flush，工具大输出在上下文与 Trace 双层截断；
  - 区分**公开通过**、**公开+隐藏双测通过**、**正常交付（`completed` 且双测通过）**、**补丁独立回放一致**四项口径，不把预算耗尽后的补验通过混计为 Agent 自主交付；
  - 内置 5 类确定性故障注入脚本（[fault_injection.py](scripts/fault_injection.py)）与全量自动化测试（覆盖真实 Docker 容器、stdio MCP、Uvicorn TCP SSE 断连、补丁混合换行/脏基线、检查点中断恢复、收尾证据与离线报告复算）。

---

## 4. 目录结构

```text
src/agent_harness/
  config.py          # 多提供方配置（DeepSeek / Qwen / 方舟 / 硅基流动）、计价与护栏开关
  schemas.py         # 核心契约（Role / StopReason / ToolCall / ToolResult / TraceEvent）
  closeout.py        # 需求证据模型、状态机与动态尾预算建议
  trace.py           # 单行追加 + flush 的 JSONL Trace 写入器
  cli.py             # doctor / run / eval / apply-patch / export-patch / serve / managed
  managed_client.py  # 本机配对、任务、审批、订阅、交付与经验客户端
  runtime/           # 共用运行配置、执行器、预算账本与协作调度
  sandbox/           # local / Docker 沙盒、进程树清理、patch.py 净补丁导出与预演应用
  tools/             # builtin（含原子编辑与 ::nodeid）、development、repository、symbols、skills、permissions、registry、stdio MCP
  plan/              # PlanState 结构化白板与 update_plan 动态重规划
  memory/            # AGENTS.md 项目规则、JSONL 失败经验检索、跨主题冲突检测与消融工具
  context/           # 40/60 头尾截断、工作集感知折叠、64k 互补片段保留、尾钉 Plan
  loop/              # AgentLoop、checkpoint、completion、coverage、explorer、evidence、errors、llm、verifier
  evals/             # 并发评测引擎（Semaphore + Lock）、hidden_tests 二阶段终审与失败归因
  server/            # v1 即时运行、v2 同机托管、SQLite 历史、审批、交付与 Web 控制台
benchmarks/          # 20 道自建梯度小型任务（task_01 ~ task_20，配 tests/ + hidden_tests/）
benchmarks_real/     # 20 道诊断题、24 道独立确认题、验收检查与脱敏研究归档
scripts/             # 故障注入、出题回放、对照实验与离线复算脚本（索引见 scripts/README.md）
tests/               # 自动化测试套件（含真实 Docker、stdio MCP 与 Uvicorn TCP）
docs/                # agent_workflow.md、decisions/ 选型与验收、design_decisions.md、notes/ 排障记录
examples/skills/     # 按需加载的项目技能示例（package-review/SKILL.md）
Dockerfile.sandbox   # 断网只读评测容器镜像定义（Python 3.11 + pytest）
```

---

## 5. 快速复现与离线核验

以下 PowerShell 命令从源码根目录执行，需 Python 3.11+。首次使用先运行 `python -m pip install -e ".[dev,service]"`。只使用独立 CLI 可安装基础包 `python -m pip install .`。`teloop` 与 `agent-harness` 指向同一入口。发行包包含控制台资源，样题、历史归档及 `scripts/` 需要源码目录。

### 5.1 零 API 密钥、无需 Docker：离线复算全部公开实验报告

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = (Resolve-Path src).Path

# 1. 复算 2026-12-14 的 15 组 450 趟实验与三客户端对照
python scripts/study_report.py --verify-export benchmarks_real/results/20261214

# 2. 复算 2026-12-15 双模型探针、历史 60 趟停止规则与留一敏感性
python -m scripts.decision_report

# 3. 复算 2026-12-15 收尾策略 24 趟对照与去重账本
python -m scripts.closeout_audit --check benchmarks_real/results/20261215-closeout/ark.json benchmarks_real/results/20261215-closeout/qwen.json

# 4. 复算 2026-12-15 首次编辑检查配对与精确 McNemar 检验
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/results.json
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/history.json
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/qwen.json

# 5. 核对 20 题诊断集和 24 题确认集的冻结归档，用历史配对数据核对统计方法
python -m scripts.frozen_suite --check
python -m scripts.blind_suite --check
python -m scripts.study_report frozen history
```

以上命令不重建上游仓库，不运行参考补丁。重建条件和评测开关见[脚本索引](scripts/README.md)、[冻结协议](docs/decisions/08-protocol.md)与[评分说明](docs/decisions/08-scoring.md)。

### 5.2 安装依赖、构建沙盒镜像并运行完整测试套件

```powershell
# 1. 在已安装开发和服务依赖的环境中，仅在线使用时创建模板并填写 DEEPSEEK_API_KEY
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }

# 2. 构建断网测试镜像（仅传入 Dockerfile，避免打包整个工作区）
$env:TMP = (New-Item -ItemType Directory -Force .tmp_sandbox/work).FullName
$env:TEMP = $env:TMP
$env:TMPDIR = $env:TMP
$env:PYTHONUTF8 = '1'
Get-Content -Raw -Encoding UTF8 Dockerfile.sandbox | docker build -t agent-harness-sandbox:py311 -

# 3. 运行全量单元测试与真实 Docker / MCP / SSE 集成测试
python -m pytest -p no:cacheprovider -ra tests

# 4. 运行 5 类确定性故障注入演练（零模型费用，落盘 JSONL Trace）
python scripts/fault_injection.py --output-dir runs/fault_injection
```

常规测试使用刚构建的沙盒镜像。需要完整上游装配、特定镜像或缓存的用例会检查额外条件，未满足时留意 pytest 的跳过说明。仅运行非 Docker 用例可加 `-k "not docker"`。

### 5.3 在线运行、补丁审阅与断点续跑

```powershell
# 本地检查配置、模型和沙盒。线上认证仍以真实请求为准
teloop doctor --provider deepseek --model deepseek-flash --json

# 下方 run 会调用模型，自动授权这个独立任务的 pytest
$out = 'runs/invoice-' + [guid]::NewGuid().ToString('N')
teloop run --provider deepseek --model deepseek-flash `
  --repo benchmarks/task_06_invoice_ledger `
  --task "阅读 AGENTS.md、源码与测试，修复账单精度、折后计税与锁定汇率退款 Bug，确保 pytest 通过" `
  --sandbox docker --auto-approve-pytest --max-output-tokens 1024 `
  --checkpoint "$out/state.json" --out-patch "$out/solution.patch"

# 有净修改时核对补丁和同名清单，在独立副本预演
teloop apply-patch --repo benchmarks/task_06_invoice_ledger --patch "$out/solution.patch" --status
```

`run` 保护评测材料并运行公开验收，隐藏终审由 `eval` 在模型退出后独立执行。到限后也可能有补丁，先看停止原因和验收证据。原仓写回须显式加 `--write`，与 `--status` 互斥。开发模式、续跑、离线补交付和托管审批见[使用手册](docs/agent_workflow.md)，历史 20 题实验见[复现说明](benchmarks_real/EXPERIMENTS.md)。

---

## 6. 历史小仓基线（v1–v2）与延伸技术文档

<details>
<summary>展开查看早期自建 20 题基准数据（12/08 历史快照）与 5 类故障注入摘要</summary>

### 早期 DeepSeek 12 题 × 2 次（工作集感知折叠演进）

| 实验组（`eval-20261208-053232` & `054419`） | 整体 Pass@1 | Hard (6) | Hard 均 Prompt Tokens | 整体均 Prompt Tokens |
|---|---:|---:|---:|---:|
| Baseline（关闭折叠） | 100.0% (24/24) | 6/6 | 103,074.2 | 47,265.2 |
| 初版固定窗口（`keep=4`） | 66.7% (16/24) | 0/6 | 44,652.3 *(全早停)* | 35,523.6 |
| 工作集感知折叠（`keep=2, files=6`） | 95.8% (23/24) | 6/6 | 91,634.7 (-11.1%) | 49,291.2 (+4.3%) |

### 早期 Qwen3.5-122B-A10B 20 题 + `hidden_tests/` 4 路并发

| 实验组（`eval-20261208-060124`） | 整体双测通过 | 均步数 | 均 Prompt Tokens | 均耗时 | 并发提速 |
|---|---:|---:|---:|---:|---|
| `masking_off` | 95.0% (19/20) | 11.35 | 85,792.9 | 39.63s | 3.43×（4 路） |
| `masking_on` (`keep=2, files=6`) | 85.0% (17/20) | 13.60 | 90,141.2 | 49.97s | — |

> 注：历史批次共 3 次公开绿、隐藏红。其中 `task_02_ini_parser` 两次因当时源码注释未写明分号行尾注释属规格不一致，现已补齐说明；`task_07_event_bus` 一次为真实漏测通配边界。历史记录保持原值。

### 5 类确定性故障注入（`scripts/fault_injection.py`）

1. **工具超时**：慢工具 `803ms` 兜底中止 + `run_pytest` `1238ms` 强杀 Windows 孙进程树；
2. **270KB 超大输出**：上下文 40/60 头尾截断至 2,000 字符，Trace 预览压至 4,465 字节（-98.3%）；
3. **跨主题冲突 Memory**：精准检出跨 `topic` 矛盾经验，`suppress` 拦截冲突条目仅放行干净条目；
4. **30 工具裁剪**：核心常驻 + 相关性 Top-K 裁至 10 个，单轮省 50.3% Schema 字符；
5. **穿插重复读未改文件**：绕过纯只读滑窗的重复读在第 3 步提醒、第 5 步 `LOOP_DETECTED` 熔断，同时放行顺序翻页。

</details>

**延伸技术文档**：
- [分阶段技术选型与验收记录](docs/decisions/README.md)
- 10 项核心工程取舍与实证边界：[docs/design_decisions.md](docs/design_decisions.md)
- [独立 CLI 与托管控制台的开发、审批、恢复和交付](docs/agent_workflow.md)
- [冻结评测的统计方法和发布条件](docs/decisions/08-statistics.md)
- 排障演进实录（含真实踩坑与 Trace 定位）：[docs/notes/failures.md](docs/notes/failures.md)
- 开源框架源码对照（`mini-swe-agent` / `Gemini CLI` / `Claude Code`）：[docs/notes/harness_reading.md](docs/notes/harness_reading.md)
- Session / Memory / RAG 边界笔记：[docs/notes/session_memory_rag.md](docs/notes/session_memory_rag.md)
- 全部脚本分类索引：[scripts/README.md](scripts/README.md)

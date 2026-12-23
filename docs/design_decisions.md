# Coding Agent 核心工程取舍与设计决策

[最新收尾对照](../benchmarks_real/results/20261215-closeout/REPORT.md) · [首次编辑检查配对](../benchmarks_real/results/20261215-coverage/REPORT.md) · [双模型探针与停止规则](../benchmarks_real/results/20261215/REPORT.md) · [20 题上游仓库实验全表](../benchmarks_real/results/20261214/REPORT.md) · [20 题来源](../benchmarks_real/SOURCES.md)

本文档按可复查的实验记录，整理 `teloop` 在交付隔离、工具边界、上下文策略、任务收尾、断点恢复、仓库检索、只读探索与记忆复用上的 10 项核心工程取舍。所有数据均可使用仓库附带的脱敏归档离线复算。

---

## 1. 文件副本还是 Git worktree：补丁到底属于谁

**选择**：运行时读取用户当前文件的独立副本。编辑工具记录每个目标首次成功修改前的字节与最后一次修改后的字节，只导出净差异。写回前对补丁、目标集合、文件原始摘要和临时副本预演结果逐项核对，用户显式 `--write` 写回后仍由用户自主暂存与提交。

**为什么保留用户的在途修改**：假设 `HEAD` 中超时为 10 秒，用户在工作区已改为 30 秒且尚未提交，Agent 要修的是相邻函数的异常处理。直接与 `HEAD` 比较会把 30 秒超时混进补丁；只从 `HEAD` 创建 worktree 又看不到用户依赖的 30 秒现场。以 30 秒的工作区字节为运行起点，才能把 Agent 的改动与用户的在途工作解耦。若任务期间用户又将 30 秒改为 60 秒，摘要不匹配会直接拒绝写回。

**代价与改选条件**：文件复制有时间与空间开销，且剪掉 `.git` 历史后无法处理依赖分支/提交历史的任务。若核心场景演进为多分支长任务，应改评估 `git worktree`，并显式定义未提交改动迁移、忽略规则与冲突语义。

**预检后原文件并发变更的边界**：预检与写入之间仍存在 TOCTOU 窗口，跨文件应用亦不具备数据库事务语义。摘要校验用于防范过期基线与意外损坏，不替代并发写入锁或补丁来源信任校验。

参考实现：[patch.py](../src/agent_harness/sandbox/patch.py) · [test_delivery.py](../tests/test_delivery.py)

---

## 2. 工具能力给到哪一层：评测模式与开发模式为何分离

**取舍**：通用 Shell 表达能力强，但评测时难以区分模型修了实现、改了测试还是篡改了运行条件。默认评测模式仅开放显式必需的只读/受控编辑与 `run_pytest`，写入前拦截测试路径、验收前后双次核对测试 SHA-256 指纹。开发模式（`--mode dev`）额外允许维护测试、通过 `create_file`（`os.link` 独占原子创建，绝不覆盖已有文件）新建文件，并在 Docker 内执行限定参数命令（`python_syntax` / `json_validate` / `unittest` 发现）。`edit_file` 要求唯一精确命中，零命中与多命中均返回定位信息，避免猜测替换位置。

**实测反例**：工具执行成功不代表结果能回答当前问题。第 19 题豆包紧凑组第 10 步编辑后连续运行上游 `tests/test_requirements.py`——新副本上起点和第 10 步均 5,406 项全过，而默认验收始终失败，第 25 步又撤回改动。按工具成功计数为 2 次编辑，按有效交付计为 0。

**为什么不默认跑完整上游套件**：第 17 题上游并发用例需创建 100 个线程；起点和两份补丁在默认 64 PID 上限下均报错，单独放宽到 128 后均通过，而默认验收仍能区分哪份补丁正确。更合理的分层是先跑可区分目标行为的最小验收，再补相关回归，并将环境/依赖故障与实现断言失败分开记录。即便限制命令，Python 导入模块时仍可执行任意代码，因此必须保留容器断网与资源隔离。

参考实现：[development.py](../src/agent_harness/tools/development.py) · [builtin.py](../src/agent_harness/tools/builtin.py) · [docker.py](../src/agent_harness/sandbox/docker.py) · [environment.json](../benchmarks_real/results/20261215/environment.json)

---

## 3. 用什么题目与模型才能真正测出 Harness 的作用

**先固定题目，再换执行策略**：固定 3 个真实开源 Python 仓库（`more-itertools`、`click`、`packaging`）的 20 个上游第一父提交，确认起点恰有 1 个公开目标失败、1 个回归通过，且参考修复通过公开与隐藏双测。题目不提供源码文件路径，模型需自主定位。该题集用于检验 Harness 工程假设，不代表多语言超大单仓或官方 SWE-bench 榜单成绩。

**模型选择边界**：模型过强时两条路线往往全过，过弱时双双卡死在找文件，两个极端都难以区分 Harness 策略。例如 [20261215 探针](../benchmarks_real/results/20261215/REPORT.md) 中，豆包完成 3/5 可用于观察编辑后的验证与收尾，Qwen 0/5 且 4 次未成功编辑，适合定位探索阶段阻塞。

**不同模型不能直接按总费用排性价比**：各模型分词、单价、缓存折扣不同，且零交付时“每次成功成本”无分母。不同批次（历史 15 组 450 趟、同版本收尾 60 趟、双模型 10 趟、收尾 24 趟、覆盖 10 对）各自独立计分，不跨批混拼。

参考实现：[real_suite.py](../scripts/real_suite.py) · [paid_probe.py](../scripts/paid_probe.py) · [validation.json](../benchmarks_real/results/20261214/validation.json)

---

## 4. 如何区分“正常探索”与“原地空转”

**按可见行区间判重**：按文件名计数会误杀大文件顺序翻页，按精确行号比对又容易被行号微调绕过。执行循环记录每次 `read_file` 实际交付给模型的连续可见行段（头尾截断丢弃的中间行不计入），在本次读取中查找被历史记录重复覆盖的连续半页；文件一旦被成功修改即清空旧统计。

**算法与复杂度**：设当前可见段长为 $L$，阈值长度为 $\lceil L / 2 \rceil$。每条历史区间与当前段求交后，若交集长度达标，则对应一段合法半页起点区间；用差分数组在起止点加减 1，前缀和峰值即为历史最大覆盖次数。单次判定时间 $O(H + L)$、额外空间 $O(L)$（$H$ 为该文件历史区间数），且互不相交的两段阅读不会被错误相加。

**证据与边界**：小型题 09/10/12 各 3 次，按文件计数 3/9，改按区间后升至 7/9（代价多用 361,370 tokens，净增主要来自 12 号）。

**半程行动提醒**：总预算 ≥ 10 步且过半仍无成功编辑时，发出一次温和聚焦提醒（保留“只查一个区分性关键问题”选项，不强迫盲改）。在 `01–16` 题上双测从 `23/48 → 33/48`（11 胜 1 负 36 平，零编辑从 9 降至 1）；在新增 `17–20` 题上从 `6/12 → 9/12`（净增集中在 17 号）。逐题留一敏感性检查表明，该收益并非单题偶然，但在未触发的轨迹上不会产生影响。

参考实现：[engine.py](../src/agent_harness/loop/engine.py) · [trace_review.py](../scripts/trace_review.py) · [decision_report.py](../scripts/decision_report.py)

---

## 5. 上下文折叠：何时“少发 Token”反而更贵

**设计目标**：保留足以继续修改的最小互补证据。全量历史会重复发送陈旧输出；仅靠近期窗口和活跃文件数的紧凑策略会挤掉多文件耦合上下文，触发循环重读。默认策略在近期消息与活跃工作集之外，利用 `AGENT_RETAIN_OBSERVATION_CHARS=64000` 字符软预算按新到旧保留互补行段与检索结果，自动排除已被编辑替换的旧源码、重复行段和旧计划。

| 同版本真实题 20 道 | 双测通过 | 正常交付 | 无成功编辑 | 总 Tokens | 总 Tokens / 双测通过数 |
|---|---:|---:|---:|---:|---:|
| 关闭折叠（全量） | 11/20 | 9/20 | 3 | 6,165,402 | 560,491 |
| 紧凑折叠（仅近期+工作集） | 1/20 | 1/20 | 15 | 1,287,833 | 1,287,833 |
| 补充保留互补片段（默认） | 12/20 | 8/20 | 1 | 4,889,671 | 407,473 |

失败开销计入分母后，紧凑组单趟最便宜、单位成功成本反而最贵；补充保留组相比全量总用量下降 **20.7%**，但 15 题平局（3 胜 2 负）、正常交付少 1 题，因此不能宣称“稳定提升通过率”。此外，“编辑后返回小文件快照 + 24,000 字符窗口”虽把自建小题从 18/20 推到 20/20，迁移到真实仓库却双双跌至 3/20，说明小型基准的局部最优不可直接外推到真实代码库。

参考实现：[manager.py](../src/agent_harness/context/manager.py) · [stopping.json](../benchmarks_real/results/20261215/stopping.json)

---

## 6. 正确补丁已出现，执行器该不该直接停机？

**离线逐版本重放证伪“公开绿就停”**：将每次有成功写入的完整工具轮视为一个候选版本，在干净副本中重建并依次运行默认公开测试与隔离隐藏测试；停止选择器只能看到在线可见信号，隐藏结果仅用于事后判分。

| 停止截断规则 | 历史 60 趟（原双测 24） | 本轮 10 趟（原双测 3） |
|---|---:|---:|
| 沿用真实结局 | 24/60 | 3/10 |
| 编辑后任意自测成功即停 | 24/60 | 2/10（误截 1 份） |
| 首次编辑后查公开，通过即停 | 22/60 | 3/10 |
| 每次编辑后查公开，首次通过即停 | 21/60 | 3/10 |
| 局部自测成功后复核公开，通过才停 | 24/60 | 3/10 |

**为什么“每次编辑查公开、一绿就停”反而少过 3 次？** 强制截断掐死了后续未完成的显式需求修复：
- **第 01 题（`more-itertools`）**：修好超长序列比较后公开测试即绿，但独立检查显示 `hash()` 仍抛异常，后续步骤才补全哈希且保持 `len()` 溢出契约；
- **第 11 题（`click`）**：第 19 步支持单次调用参数覆盖使公开测试通过，但未在 `finally` 恢复原状态污染下一次调用，第 20 步才修全；
- **第 06 题（`packaging`）**：第 12 步已双测通过，但第 13 步进一步把误导性的“空标签”异常文案修正为具体解释器报错。

**在线对照与开关取舍（[20261215-closeout](../benchmarks_real/results/20261215-closeout/REPORT.md) & [20261215-coverage](../benchmarks_real/results/20261215-coverage/REPORT.md)）**：
- 在豆包 6 组 × 3 题 + Qwen 2 组 × 3 题对照中，保留主动复核提示（A）、可执行需求清单（B）、动态尾预算（C）为**独立可选开关**，默认全部关闭。原因是第 06 题全策略组（E）虽把基线“第 16 步修对但耗尽预算”改进为“第 14 步正常交卷”，但合并 3 题总用量反增 6.63%，且无证据证明跨任务通过率提升；
- 在 01 题上游分步反例（[counterexample.json](../benchmarks_real/results/20261215-closeout/counterexample.json)）中，只应用比较修复时默认验收已绿，但逐项证据清单精准指明 `hash` 失败并拒收交卷；补齐哈希修复后旧证据自动失效、复验通过；
- 将需求检查提前到首次编辑（`--early-coverage`）在 10 道新题配对中仅 3 题触发（7 题小模型零编辑），通过率 B 组 3/10、提前组 2/10，正常交付均 2/10（McNemar $p = 1$）。但事后上游回归排查暴露出第 03 题原验收漏检 `test_slicing_reset` 回归、第 02 题 B 组补丁破坏一次性迭代器首元素——**证明“检查覆盖什么边界”比“何时触发检查”更具决定性**；
- 同期根据 Qwen 的 8 次空正文零工具 `stop` 响应，在 [completion.py](../src/agent_harness/loop/completion.py#L204-L221) 增加 `invalid_submission` 协议重试，避免把空响应/截断响应送入昂贵的提交验收。

参考实现：[closeout.py](../src/agent_harness/closeout.py) · [completion.py](../src/agent_harness/loop/completion.py) · [coverage.py](../src/agent_harness/loop/coverage.py) · [stop_study.py](../scripts/stop_study.py)

---

## 7. 失败恢复与断点续跑：哪些动作可以重放？

**状态边界**：仅保存聊天记录无法恢复执行。检查点通过 `FileLock` + `os.fsync` + `os.replace` 原子落盘对话、计划、净改写文件内容、循环计数与预算，并绑定任务、模型、工具与源仓库文件摘要哈希（任一变化即拒绝混用）。

| 状态 | 已知事实 | 允许的恢复动作 |
|---|---|---|
| `pending` | 完整模型响应已落盘并记账 | 从上个完整轮次重建工作副本，消费已保存响应，不重发请求 |
| `ready` | 本轮工具执行完毕，状态一致 | 直接进入下一轮 |
| `finished` | 已达终态 | 拒绝重复续跑 |
| 请求超时且无回执 | 服务端是否执行/计费未知 | 按窗口保守预留预算，人工核对后再决策 |

**两类真实校验**：
1. **可控进程退出演练（[resume.json](../benchmarks_real/results/20261214/resume.json)）**：第 4 步收到响应退出（13,966 tokens）→ 重启消费响应完成编辑后再次退出（仍为 13,966 tokens）→ 第 3 进程跑至第 12 步（57,133 tokens）通过新增测试与双测；
2. **线上真实限流/超时事故修复（[paid_probe.py](../scripts/paid_probe.py) + [probe_recovery.py](../scripts/probe_recovery.py)）**：计费适配层曾为隐藏响应正文把 429 异常统一包装为普通异常，导致外层退避失效；修正后保留 429 类型并剥离正文。对中断前的 36 次纯只读/计划工具响应（265,676 tokens）做了带事件哈希校验的保守重放，明确禁止重放任何写文件与命令执行。系统不承诺跨网络服务的 `exactly-once`。

参考实现：[checkpoint.py](../src/agent_harness/loop/checkpoint.py) · [probe_recovery.py](../scripts/probe_recovery.py) · [test_checkpoint.py](../tests/test_checkpoint.py)

---

## 8. 仓库级检索与只读探索子任务：为什么保持可选？

**离线定位 vs 在线修复分离评价**：[symbols.py](../src/agent_harness/tools/symbols.py) 仅用 Python AST 解析定义、导入与静态调用图（不执行待测代码），离线 20 题前三文件召回率从词项计数 `57.5%` → 混合排序 `77.5%` → 图排序 `82.5%`（首位命中 11/20，略低于仓库地图 12/20）。

**在线 9 题完整配对对照（DeepSeek，25 步上限，子任务最多占 4 步共享预算）**：

| 策略 | 双测通过 | 正常交付 | 总 Tokens | 首次成功编辑中位步数 |
|---|---:|---:|---:|---:|
| 不预注路径（基线） | 4/9 | 3/9 | 1,861,686 | 7.0 |
| 混合排序 | 4/9 | 1/9 | 2,692,445 | 12.0 |
| 图检索 | 5/9 | 3/9 | 2,053,596 | 8.5 |
| 图检索 + 自由探索摘要 | 2/9 | 1/9 | 2,083,700 | 12.0 |
| 图检索 + 来源校验引用 | 6/9 | 2/9 | 2,187,013 | 13.0 |

**结论**：自由摘要丢失行号出处导致明显退化（2/9）；在 [evidence.py](../src/agent_harness/loop/evidence.py) 强制要求结论引用工具登记的 `E1/E2` 证据编号后，相对自由摘要呈 `4 胜 0 负 5 平`，但相对纯图检索仅 `2 胜 1 负 6 平` 且多耗 133k tokens、少 1 次正常交付。因此默认关闭探索子任务，仅作为定位困难的大仓库可选开关。

参考实现：[symbols.py](../src/agent_harness/tools/symbols.py) · [repository.py](../src/agent_harness/tools/repository.py) · [explorer.py](../src/agent_harness/loop/explorer.py) · [evidence.py](../src/agent_harness/loop/evidence.py)

---

## 9. 经验复用（Memory）与项目技能（Skills）的消融边界

- **失败经验复用**：经验只来自人工复核后的失败样本，带来源排除（禁止在原题召回）与单条停用（`--retire`）。在 5 题完整配对（无经验 / 启用 / 单条停用）中，虽然总分呈现 `4/5 → 5/5 → 4/5`，但逐题排查发现真正失去被停用经验的第 10 题依然通过，掉分的是注入内容完全未变的第 20 题——说明单次小样本总分差不能归因为单条记忆因果收益，记忆默认关闭以防负向干扰；
- **项目技能（Skills）**：支持发现 `.agents/skills/<name>/SKILL.md`，先注入精简目录（20 题测试中目录字符从 4,900 压至 878），按需调用 `load_skill` 加载正文且不作为脚本执行。此前 4 趟在线对照启用与关闭均为 `2/4`，暂无证据证明普遍提分，因此保持按需开启。

参考实现：[store.py](../src/agent_harness/memory/store.py) · [ablation.py](../src/agent_harness/memory/ablation.py) · [skills.py](../src/agent_harness/tools/skills.py) · [lesson_eval.py](../scripts/lesson_eval.py)

---

## 10. 同模型、同工具下的主流 Coding Agent 对照

为剥离模型与环境差异，统一使用 `deepseek-chat`（温度 0、25 次请求上限）、相同 20 道上游仓库题面、相同 5 个 MCP 封装仓库工具与同一 Docker 双测验收，对 **本项目、Kimi Code CLI 2.10.0、OpenCode 1.18.32** 进行对照（协议限制会改变外部客户端的默认工作流，仅用于观察行为差异，不代表产品默认排名）：

| 客户端 | 双测通过 | 模型请求数 | 总 Tokens | 自测调用数 | 末次编辑后自测绿但终验失败 |
|---|---:|---:|---:|---:|---:|
| **teloop（本项目）** | **13/20** | 311 | 4,861,123 | **74** | **4** |
| **Kimi Code CLI 2.10.0** | **14/20** | 276 | 7,330,565 | 34 | 3 |
| **OpenCode 1.18.32** | **13/20** | 299 | 5,093,642 | 33 | 2 |

**核心观察**：本项目与 Kimi Code 共同通过 12 题、各自独过 1 题与 2 题，总分差距极小；但行为剖面暴露了明确短板——**本项目发起了 74 次自测（约另两方的两倍），仍有 4 次末次自测通过却在独立终验失败**。这直接驱动了第 6 节对“有效测试选取与收尾证据核对”的深入研究。

参考实现：[compare_agents.py](../scripts/compare_agents.py) · [client_behavior.py](../scripts/client_behavior.py) · [support.json](../benchmarks_real/results/20261215/support.json)

---

## 离线复算入口（无需密钥或 Docker）

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = (Resolve-Path src).Path
python scripts/study_report.py --verify-export benchmarks_real/results/20261214
python -m scripts.decision_report
python -m scripts.closeout_audit --check benchmarks_real/results/20261215-closeout/ark.json benchmarks_real/results/20261215-closeout/qwen.json
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/results.json
```

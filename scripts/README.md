# 脚本与评测入口

新增[通用任务评测](../benchmarks_general/v1/README.md)。在项目根目录用 `python -m scripts.general_bench check` 检查开发集，用 `python -m scripts.general_bench export --general-only business.jsonl` 导出 24 道纯业务题。默认不读[独立留出题](../benchmarks_general/README.md)。

**只想核对已发布结果时，先跑下方九条离线命令。** 它们不需要模型密钥、Docker 或上游仓库。准备上游文件、执行检查、运行模型是三件独立的事。本文末尾保留旧实验入口，带 `frozen` 的新命令单独管理批次。

## 从源码开始

在项目根目录使用 Python 3.11 或 3.12，建议先建独立虚拟环境。下面两条安装命令按需选一条。第一条安装复算公开归档所需的基础依赖，第二条还包含测试与服务依赖。离线机器可用已准备的 wheel 目录和 pip 的 `--no-index --find-links`。

```console
python -m pip install -e .
python -m pip install -e ".[dev,service]"
```

[发行包](../pyproject.toml)安装 `teloop`、兼容入口 `agent-harness` 和运行库。[安装检查](package_smoke.py)分别测试直接构建的 wheel 和从 sdist 重建的 wheel。研究命令还依赖仓库内的 `scripts/`、`benchmarks_real/` 与当前源码。冻结批次会核对实际导入的 `src/agent_harness`。单独安装 wheel 不会提供实验材料。镜像、上游 Git 对象、已验证套件和私有批次各自保存。

Windows PowerShell 建议使用以下设置。所有命令都在同一个终端执行。

```powershell
New-Item -ItemType Directory -Force -Path .tmp_sandbox/work | Out-Null
$env:TMPDIR = $env:TMP = $env:TEMP = (Resolve-Path .tmp_sandbox/work).Path
$env:PYTHONUTF8 = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"
```

在 Bash 中可以使用以下设置。

```bash
mkdir -p .tmp_sandbox/work
export TMPDIR="$PWD/.tmp_sandbox/work" TMP="$PWD/.tmp_sandbox/work" TEMP="$PWD/.tmp_sandbox/work"
export PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1
```

## 用仓库内的归档复算

```console
python -m scripts.study_report --verify-export benchmarks_real/results/20261214
python -m scripts.decision_report
python -m scripts.closeout_audit --check benchmarks_real/results/20261215-closeout/ark.json benchmarks_real/results/20261215-closeout/qwen.json
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/results.json
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/history.json
python -m scripts.coverage_analysis --check benchmarks_real/results/20261215-coverage/qwen.json
python -m scripts.frozen_suite --check
python -m scripts.blind_suite --check
python -m scripts.study_report frozen history
```

前六条复算旧比较、停止规则、收尾和覆盖实验。随后两条分别检查 20 道诊断题 `public-v2` 和 24 道盲测题 `blind-v1` 的登记材料、实例与判定。`history` 复核旧实验 450 条记录，其中 284 条真实仓库记录可按参考改动分层，在原批次内部重算配对。另 166 条小型题单列。旧双测及正常交付结果不能换算成新策略的可回放交付率。

[CI](../.github/workflows/ci.yml) 在 Linux 与 Windows 的 Python 3.11、3.12 矩阵中加入盲测归档和历史配对复算。后者仅打印核验量和纳入量，管道中任一步失败都会令任务失败。Ubuntu 作业保留原七项复算、通用镜像和 Docker 测试。手动选择 `validate_upstream` 时，另用旧 `real_suite.py` 检查 20 题的上游原版和参考修复。它不负责新盲测。

本地在没有 Git、Docker 搜索路径和模型环境变量的源码副本上，以基础依赖和服务依赖分别跑过九条命令。Python 审计钩子拦截读入 `.env`、网络访问和启动外部命令，九条复算均无触发。分别截断副本里的盲测归档、历史试次，两个新增命令均以非零状态退出。

| 同一组 24 道盲测题 | 实测校验范围 | 仍未验证 |
| --- | --- | --- |
| `--check` | 核对可信归档与现有检查文件，复算 24 题、50 项要求与全量摘要 | 本机 Git 对象和真实执行结果 |
| `--materialize-only` | 用五个本地 bare 缓存重取源文件。装配的 553 个文件逐字节匹配完整验收目录 | 尚未执行用例，不生成可建批的 `suite.json` |
| 完整重建 | 两套独立缓存的装配结果相同。每套对原版和参考版各运行三个范围，共 144 次 pytest，每个版本核对 146 个实例 | 模型表现、正式实验用量和发布效果 |

完整重建的镜像身份与测量记录见[冻结说明](../docs/decisions/08-freeze.md)。自动 CI 选用归档复算，可以在没有原镜像和上游缓存时发现登记内容变化。每次提交都下载上游会额外依赖网络和仓库可用性，即使下载成功也无法证明测试环境相同。

## 组装 20 道诊断题和 24 道盲测题

完整重建需要 Git、运行 Linux 容器的 Docker 及受信任的原镜像。旧题构建器按 `agent-harness-sandbox:py311` 找镜像。冻结批次要求它对应登记的 ID。盲测直接按 ID 核对 `linux/amd64`、容器内 Python 3.11.16 和 pytest 8.3.4。可以用 `docker image load -i` 载入本地保管的原镜像归档，再查看实际身份。

```console
docker image inspect agent-harness-sandbox:py311 --format "{{.Id}} {{.Os}}/{{.Architecture}}"
```

本次登记 ID 为 `sha256:1d7343d1f50c34ff098d20413db6addbbcdd36730874da96032b86f22350f99e`。[Dockerfile.sandbox](../Dockerfile.sandbox) 使用浮动基础镜像，重新构建同名标签无法保证相同 ID。没有原镜像时仍可复算公开归档，或用已有完整装配做 `preflight`。

- [旧题](frozen_suite.py)需要 `runs/real/source/` 下三个上游 bare 仓库，以及 `runs/real/wheels/` 中的 `flit_core` 3.12.0、4.2.0。缓存缺失时主机会自动访问 GitHub 或包索引。断网运行前须备齐。[历史补丁复查](../docs/decisions/03-suite.md)另需原批次，普通组装不用 `--history`。
- [盲测](blind_suite.py)默认读取 `.tmp_sandbox/upgrade/blind_sources/` 的五个 bare 仓库。首次允许从 GitHub 下载时，在下方第二条命令末尾加 `--fetch`。已有缓存用 `--cache` 指定，输出和缓存目录不能重叠。
- 使用两个新的输出目录。保留原始 Git 文件、候选和补丁的字节。登记检查文本允许 LF 与 CRLF 两种检出，运行时仍按实际文件字节冻结。避免通过 PowerShell 文本重定向保存补丁、压缩文件或镜像。

```console
python -m scripts.frozen_suite --out .tmp_sandbox/upgrade/public-v2 --jobs 2
python -m scripts.blind_suite --output .tmp_sandbox/upgrade/blind-v1 --jobs 2
```

## 零发送预演和报告

`--suite` 指向同时包含 `suite.json`、逐题回执和 `suite/` 的完整目录。每次建批都要用新的 `--run`。`preflight` 核对全部真实运行配置，不启动 Docker。`smoke` 使用同一运行器和冻结镜像，费用预占在模型发送前拦截请求，仍执行真实终检。示例 G 仅用于检查多助手分支。

```console
python -m scripts.study frozen preflight --mode diagnostic --suite .tmp_sandbox/upgrade/public-v2 --run runs/diagnostic-check
python -m scripts.study frozen preflight --mode blind --candidate G --suite .tmp_sandbox/upgrade/blind-v1 --run runs/blind-check
python -m scripts.study frozen smoke --mode diagnostic --suite .tmp_sandbox/upgrade/public-v2 --run runs/diagnostic-smoke --first 1
python -m scripts.study frozen smoke --mode blind --candidate G --suite .tmp_sandbox/upgrade/blind-v1 --run runs/blind-smoke --first 3
```

省略 `--first` 会执行整张清单。上例诊断有 160 个分配，盲测有 216 个。前者实际跑 1 项，后者跑 3 项，其余保留为缺失。零发送、助手跳过、未执行和中断分开记录。预演没有模型效果结论。

```console
python -m scripts.study_report frozen score --run runs/diagnostic-smoke --suite .tmp_sandbox/upgrade/public-v2
python -m scripts.study_report frozen report --run runs/diagnostic-smoke
python -m scripts.study_report frozen verify --run runs/diagnostic-smoke
python -m scripts.study_report frozen score --run runs/blind-smoke --suite .tmp_sandbox/upgrade/blind-v1
python -m scripts.study_report frozen report --run runs/blind-smoke
python -m scripts.study_report frozen verify --run runs/blind-smoke
```

首次 `score` 用冻结镜像从干净底本复验公开目标与相邻回归、必验实例和隔离终审，生成 `scores.json` 和独立凭据。`report` 生成 `report.json`、`report.md`。`verify` 从批次原件重算并核对两份报告。后两步无需 Docker、上游缓存或模型密钥。若报告使用 `--review`，复算时须提供同一份绑定评分摘要的审查文件。详见[评分实测](../docs/decisions/08-scoring.md)与[统计和发布判断](../docs/decisions/08-statistics.md)。

若要让 pytest 也运行完整套件相关测试，先安装测试依赖，并让下列三个变量分别指向两个装配根目录和盲测 Git 缓存。PowerShell 示例使用上面的默认路径。

```powershell
$env:TELOOP_DIAGNOSTIC_SUITE = (Resolve-Path .tmp_sandbox/upgrade/public-v2).Path
$env:TELOOP_BLIND_SUITE = (Resolve-Path .tmp_sandbox/upgrade/blind-v1).Path
$env:TELOOP_BLIND_CACHE = (Resolve-Path .tmp_sandbox/upgrade/blind_sources).Path
python -m pytest -p no:cacheprovider -ra tests/test_frozen_study.py tests/test_frozen_score.py tests/test_frozen_score_replay.py tests/test_frozen_report.py
```

未设置相应装配变量或缺少盲测来源缓存时，依赖它们的测试会注明跳过原因。不要把 `--materialize-only` 的输出目录填进去，它缺少完整回执。没有 Docker 时可在测试命令末尾加 `-k "not docker"`。

## 正式计划和付费边界

以下命令只冻结计划或显示帮助，均不调用模型。诊断先比较 current 与 A–G，盲测候选须在看到结果前确定。G 是命令示例。

```console
python -m scripts.study frozen experiment --mode diagnostic --suite .tmp_sandbox/upgrade/public-v2 --run runs/diagnostic-plan
python -m scripts.study frozen experiment --mode blind --candidate G --suite .tmp_sandbox/upgrade/blind-v1 --run runs/blind-plan
python -m scripts.study frozen execute --help
```

诊断上界为 4,000 次物理请求、56 美元。盲测每题每组重复三次。候选为 D–G 之一时，除 current 外还与去协作的 C 组比较，三组合计上限为 5,400 次、75.60 美元。候选为 A–C 之一时只与 current 比较，两组合计上限为 3,600 次、50.40 美元。详见[冻结协议](../docs/decisions/08-protocol.md)。

**只有另行确认后执行 `python -m scripts.study frozen execute` 才会发起正式模型请求。** 核对原 `plan.json` 的任务、组别、顺序与预算，使用原 `--suite` 和 `--run`，向 `--confirm` 提供完整 `protocol_digest`，向 `--budget-usd` 提供精确的 `budget_usd`。该步读取进程环境的 `DEEPSEEK_API_KEY`，冻结入口不加载 `.env`。正式计划不支持截取前几项，启动过的目录不能重新派发。

迁移复算请私下保留完整批次和原始回执。不要把密钥、原始请求或轨迹、用户仓库和补丁、终审 XML、私有审查材料、Git 缓存、上游装配或镜像归档上传到公共仓库或 CI 产物。参考修复通过只验证评分器。缺失用量、未决请求和风险预留都要单列，完整成本未知或零次成功时不承诺单位交付成本。

## 历史工具索引

表中“离线”表示不调用模型。安装依赖、拉取上游和准备镜像仍可能联网。“在线”入口可能产生费用，旧命令的启动条件各自独立。

### 1. 工程韧性与演练

| 脚本 | 网络/模型 | 说明 |
|---|---|---|
| `fault_injection.py` | 离线 | 一键运行 5 类确定性故障注入（超时杀进程树、270KB 大输出截断、跨主题冲突 Memory、30 工具裁剪、穿插重复读） |
| `resume_drill.py` | 在线 | 两次主动进程退出后从检查点恢复，验证账本、新增测试与补丁回放 |

### 2. 上游真实仓库题库与离线评测工具

| 脚本 | 网络/模型 | 说明 |
|---|---|---|
| `real_suite.py` | 离线（缺少上游或构建依赖时会下载） | 从 3 个上游仓库固定 20 个父提交，校验起点失败与参考修复通过，支持补丁独立回放 |
| `retrieval_eval.py` | 离线 | 在 20 题上离线评估词项、仓库地图、AST 符号引用、混合检索的前三召回 |
| `lesson_eval.py` | 离线 | 验证历史失败经验在真实任务上的命中、来源排除与单条停用 |
| `skill_eval.py` | 离线 | 验证项目技能目录压缩与只读 `load_skill` 正文/附录加载 |
| `trace_review.py` | 离线 | 按 `run_id` 对齐 Trace 与验收结果，辅助人工归因并从已复核记录生成经验库 |

### 3. 2026-12-14 真实仓库消融与多客户端对照

| 脚本 | 网络/模型 | 说明 |
|---|---|---|
| `study.py` | 在线 | 驱动 15 组 DeepSeek 配对实验（半程提醒、折叠、可见区间判重、上下文保留、检索、探索、记忆、技能） |
| `study_report.py` | 离线 | 聚合实验结果并导出脱敏统计；`--verify-export` 离线复算 450 趟统计与客户端对照 |
| `compare_agents.py` | 在线 | 同模型、同 5 个 MCP 工具对比本项目、Kimi Code CLI 与 OpenCode |
| `compare_mcp.py` | 离线 | 为外部 CLI 提供隔离的 5 工具 stdio MCP 桥接 |
| `client_behavior.py` | 离线 | 统计三客户端的工具调用顺序、自测次数与末次自测假绿比例 |
| `paired_effects.py` | 离线 | 对中断批次提取完整配对子集并计算胜/负/平 |

### 4. 2026-12-15 双模型探针、停止规则与事故恢复

| 脚本 | 网络/模型 | 说明 |
|---|---|---|
| `paid_probe.py` | 离线检查 / `--phase` 在线 | 方舟豆包与硅基流动 Qwen 的固定小样本探针、预算守卫与补丁回放 |
| `probe_recovery.py` | 离线 | 针对限流/超时中断的只读工具响应保守重放与事件哈希核对 |
| `probe_audit.py` | 离线 | 逐编辑轮在干净副本重建中间代码版本并复验公开与隐藏测试 |
| `stop_study.py` | 离线 | 在历史 60 趟（90 版本）与本轮 10 趟（26 版本）上离线评估 4 种停止条件 |
| `probe_environment.py` | 离线（需 Docker） | 交叉复验上游测试依赖、PID 限额与默认验收的差异 |
| `probe_cases.py` | 离线 | 报告专用的事后行为检查用例（01/06/11/17 号反例） |
| `decision_report.py` | 离线 | 复算 `benchmarks_real/results/20261215` 的预算、停止规则与逐题留一敏感性 |

### 5. 2026-12-15 收尾策略与首次编辑覆盖实验

| 脚本 | 网络/模型 | 说明 |
|---|---|---|
| `closeout_suite.py` | 离线（需 Docker） | 预检收尾 3 题的公开需求检查项与参考修复 |
| `closeout_study.py` | 在线（需 `--run`） | 运行 6 组豆包与 2 组 Qwen 等预算收尾策略对照 |
| `closeout_audit.py` | 离线 | 复核 24 条收尾轨迹、补丁清单与去重用量；`--check` 只读校验脱敏归档 |
| `closeout_routes.py` | 离线 | 离线比较“等自测/首次编辑/每轮编辑”三种需求检查时机与动态尾预算触发点 |
| `closeout_counterexample.py` | 离线（需 Docker） | 对第 01 题分步应用上游比较修复与哈希修复，验证逐项证据拦截漏修 |
| `closeout_protocol.py` | 离线重放 / 在线短复验 | 复现并核对 Qwen 空正文零工具 `stop` 响应的 `invalid_submission` 修复 |
| `coverage_pair.py` | 在线（需 `--run`） | 10 道不重叠上游题的 B 组 vs `--early-coverage` 豆包配对实验 |
| `coverage_history.py` | 离线重放 + 在线分叉 | 复用历史 3 题 B 组前缀，验证首次编辑提前检查的差异 |
| `coverage_qwen.py` | 在线（需 `--run`） | Qwen 3 题小样本复验 `--early-coverage` |
| `coverage_analysis.py` | 离线 | 计算精确 McNemar 检验、补丁回放与用量汇总；`--check` 校验脱敏归档 |
| `coverage_upstream.py` | 离线（需 Docker） | 在隔离副本运行相关上游回归套件，检查自建验收覆盖缺口 |
| `coverage_gap.py` | 离线（需 Docker） | 回放第 03 题切片回归拦截与第 02 题一次性迭代器反例 |

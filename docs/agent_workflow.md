# 用 teloop 完成一次仓库修改

双击项目目录的 [teloop-web.cmd](../teloop-web.cmd) 即可在网页对话中工作。需要离开页面继续执行、跨终端审批或找回补丁时，使用同一页的[后台任务面板](#6-同机托管与网页审批)。独立命令行工作流见第 1 至 3 节。原仓写回需要单独确认。

| 入口 | 谁负责执行 | 断开后怎样处理 |
|---|---|---|
| `teloop run` | 当前终端进程 | 启动时给出 `--checkpoint`，中断后用同一配置 `--resume` |
| 对话消息 | 本机服务进程 | 重新打开同一对话查看进度 |
| 对话页的后台任务 | 本机服务进程 | 网页和 `managed watch` 仅订阅。断线后可补读，服务重启后按最新尝试状态处理 |

### 安装和配置

下文使用 Python 3.11+ 和 PowerShell。示例仓库、归档与研究脚本在源码树内。将命令中的样题目录换成自己有权使用的仓库后，安装包也可在源码树外运行。应用补丁需要 Git。测试用 Docker 时按 [README 第 5 节](../README.md#5-快速复现与离线核验)准备镜像。

| 使用范围 | 从源码根目录安装 | 已有本版发行文件 |
|---|---|---|
| 独立运行、评测、预演与补交付 | `python -m pip install .` | `python -m pip install ./dist/teloop-0.1.0-py3-none-any.whl` |
| 再加 Web、托管 CLI 和服务 | `python -m pip install ".[service]"` | `python -m pip install "./dist/teloop-0.1.0-py3-none-any.whl[service]"` |

用源码包时，将上表的 wheel 文件名替换为 `teloop-0.1.0.tar.gz`，保留需要的 `[service]`。需要 pytest 和开发测试时，从源码安装 `python -m pip install -e ".[dev,service]"`。`agent-harness`、`teloop` 和 `python -m agent_harness.cli` 使用同一命令解析器。

**帮助可见与依赖齐全是两件事。** 本机用相同源码对照直接构建的 wheel 和从 sdist 重建的 wheel。两种构建分别安装基础包和服务包，四个隔离环境在源码外都能读到 7 个一级命令和 18 个托管子命令。两个基础环境实际运行 `managed list` 均以退出码 2 报出缺少 FastAPI 和 aiosqlite，两个服务环境具备所需依赖。发行验证还要检查[真实启动和页面访问](decisions/01-installation.md)。

在线运行前，在启动进程的环境中设置 `DEEPSEEK_API_KEY`，也可把源码根目录的 [配置模板](../.env.example) 复制为当前工作目录的 `.env` 并填写。已有文件请保留。自定义文件用全局参数 `teloop --env-file 路径 doctor --json`。本地诊断会检查配置及沙盒可用性，不发送推理请求，也不能据此确认上游鉴权。

```powershell
teloop doctor --provider deepseek --model deepseek-flash --json
```

同一提供方的模型按 `--model`、进程环境的 `DEEPSEEK_MODEL`、配置文件、内置缺省值的顺序选取。新模板使用 `deepseek-flash`，完全未配置时兼容值为 `deepseek-chat`。旧文件不会自动迁移。切换型号后请核对 `model_source`、`price_source` 和预算，旧型号的专用单价不会套给新型号。托管任务以**服务进程**登记的型号和上限为准。

只将允许发送给所选模型的任务和代码交给工具。模型请求发生在宿主进程，Docker 的断网限制适用于测试和受控命令。运行记录、工作副本、检查点、补丁和清单都可能包含源代码或对话，请放在受信任的私有目录。

## 1. 开发与评测权限

| 能力 | 默认评测模式 | 开发模式 `--mode dev` |
|---|---|---|
| 读文件、列目录、搜索、精确替换 | 可用 | 可用 |
| 改动已有测试或验收材料 | 写入前拦截，验收前后核对测试指纹 | 可维护测试，验收过程中仍核对指纹 |
| 新建 UTF-8 文件 | 关闭 | `create_file` 仅新建，已有目标拒绝覆盖 |
| pytest | 交互确认或显式授权 | 同左 |
| 限定命令 | 关闭 | Docker 中的 Python 语法检查、JSON 格式检查和 unittest 发现 |
| 原工作区与暂存区 | 运行时都不写入 | 运行时都不写入 |

每次运行建立独立的文件副本，不复制 Git 历史、隐藏测试、项目运行记录和常见环境凭据文件。宿主机上的普通文件仍有可能含敏感信息。使用前应确认所选仓库适合发送到模型服务。执行不受信任的代码时选用 Docker。开发模式可改测试，模型给出的通过结论仍需检查测试是否覆盖原始需求。

```powershell
$env:TMP = (New-Item -ItemType Directory -Force .tmp_sandbox/work).FullName
$env:TEMP = $env:TMP
$env:TMPDIR = $env:TMP
$env:PYTHONUTF8 = '1'
$repo = 'benchmarks/task_02_ini_parser'
$out = 'runs/dev-' + [guid]::NewGuid().ToString('N')
$common = @('--repo', $repo, '--mode', 'dev', '--sandbox', 'docker',
            '--provider', 'deepseek', '--model', 'deepseek-flash', '--show-diff',
            '--max-steps', '25', '--max-requests', '25', '--max-output-tokens', '1024',
            '--out-patch', "$out/solution.patch")
teloop run @common --checkpoint "$out/state.json" --task "修复行尾注释，保留双引号内的 # 和分号，补回归测试并验证。"
```

上例会调用模型，按终端提示核对提供方和测试请求。`-y` 跳过模型选择和确认。独立 `run` 的 `--auto-approve-pytest` 会自动批准 pytest，自测和终验都在内。再加 `--allow-commands` 才能自动执行上述三类受控命令，且必须是开发模式和 Docker。工具不接收任意 Shell 字符串。托管的授权范围见第 6 节。

运行后检查停止原因、公开验收和补丁三个结果。`run` 在 `completed` 时返回 0，达到上限时即使拿到可用补丁也返回 1。普通 `run` 不运行隐藏测试。需要隔离终审时使用带 `hidden_tests/` 的 `eval` 任务。

## 2. 中断后继续

若上一节的独立命令中断，在相同环境下保留原来的 `$repo`、`$out` 和 `$common`。新开终端时，`$out` 要指向之前的真实目录，不要再生成随机值。运行配置、计价、模式、工具及仓库基线须保持一致。

```powershell
teloop run @common --resume "$out/state.json"
```

| 停在什么位置 | 续跑行为 |
|---|---|
| 回复已保存，工具还没全部完成 | V2 检查点记录已确认工具和文件内容。恢复到最近一次确认处，复用已落盘的回复，跳过已确认工具。未经确认的副本内编辑可能重做 |
| 工具轮已确认 | 从下一轮开始，沿用已有对话、计划、预算和调查进度。新的 Trace 通过 `run_resumed` 关联之前的尝试 |
| 模型请求已标记发送，结果不明 | 保留这笔未决用量和费用风险。先核对记录，决定重试才给上述命令追加 `--retry-request 请求ID`，多笔逐个指定。每次重试还要占用新请求额度 |
| 测试或外部工具留下开始标记，结果缺失 | 停下核对。开始标记不能证明副作用已经发生，`--retry-request` 只处理模型请求。托管任务按第 6 节对应的操作处置 |
| `finished` 后缺少交付文件 | 使用下方离线补交付，无需重发模型请求或重跑工具 |

```powershell
teloop export-patch --checkpoint "$out/state.json" --out-patch "$out/recovered.patch" --show-diff
```

V2 终态保存了可重建交付物的字节，若无净修改便没有补丁。V1 旧检查点补交付还需原始的 `--repo`、`--mode` 和配置，只能复核原指纹并重建候选。旧任务升级续跑会在原路径后追加 `.v2`，保留原件。文件摘要只检验一致性，请勿使用来源不明的检查点。这里的 V1、V2 是检查点格式，和网页订阅版本分开。故障窗口见[逐工具恢复实测](decisions/04-checkpoint.md)与[离线交付实测](decisions/04-delivery.md)。

在示例题上用 `python scripts/resume_drill.py` 可主动注入两次进程退出，自动核对账本、补丁回放与测试。它使用真实模型并产生费用。

## 3. 最终 Diff 与应用

运行结束后，先审阅最终 Diff。补丁只包含编辑工具记录的净变化和新文件。已有文件用第一次成功编辑前的内容作基线，新文件基线为不存在。测试过程中生成的缓存不计入交付。若使用了上方补交付命令，以下命令中的 `solution.patch` 改用 `recovered.patch`。

例如你已经手改了解析器第一行，Agent 只改第十行。用原工作区字节做基线时，补丁只描述第十行的变化，应用后第一行仍在，暂存区也不改变。若你在运行中又改过同一个文件，预检会报告基线冲突，应先人工核对。

```powershell
Get-Content -LiteralPath "$out/solution.patch" -Encoding UTF8
teloop apply-patch --repo $repo --patch "$out/solution.patch" --status
```

预检读取补丁和同名的 `.patch.json` 清单，核对补丁摘要、目标路径和文件初始内容，在独立副本预演应用并校验最终摘要。`before` 表示目标还在写前状态，`after` 表示已写入同样内容。`mixed` 表示部分文件已写入，`drift` 表示目标含其他变化。后两种都会停止写回，仅改变目标文件换行也可能触发冲突。

确认要写回指定工作区时才执行下方命令。它不提交、不暂存、不切换分支。若想保留示例题的失败基线，请仅在自己的开发仓库或另一个副本上应用。

```powershell
teloop apply-patch --repo $repo --patch "$out/solution.patch" --write
```

工作区由文件副本提供，当前接口支持文本创建和编辑。暂未覆盖分支管理、合并冲突自动解决、文件删除与重命名。不要把未受信任来源的补丁和清单直接应用到工作区。

## 4. 可选实验开关

| 参数 | 作用 |
|---|---|
| `--no-progress-reminder` | 关闭半程仍未成功编辑时的提示。总预算小于 10 步时不触发 |
| `--edit-feedback minimal / preview / snapshot` | 编辑后只报告状态、局部预览或小文件快照。快照上限为 4200 字符和 180 行 |
| `--read-window-chars N` | 在字符预算内把保留文件数扩至最多两倍，仍以每文件最近片段为基础 |
| `--retain-observation-chars N` | 工作集开启时保留互补片段和检索结果，排除编辑前的旧源码。默认 64000 字符，0 关闭补充保留。优先保护项可能超过该软预算 |
| `--no-masking` | run 入口关闭旧工具结果折叠，单次输出上限仍生效 |
| `--retrieval map / references / hybrid / graph` | 仓库地图、静态同名引用、两者合用，或按符号关系排序并查询限定名。Python AST 无法区分所有动态绑定 |
| `--explore` | 分配总预算中至多 4 步给只读探索，主循环只接收至多 1200 字符的摘要。总预算至少 3 步 |
| `--explore-evidence` | 启动单路探索，交给主任务的定位需有工具核实的文件和行号 |
| `--explore-team` | 双路只读调查，各至多 2 步。至少剩 10 步、10 次请求且预算能同时容纳两路首请求和主任务预留。与单路互斥 |
| `--review-diff` | 有净改动，本版自测与独立公开检查都通过，才让只读助手复核一次差异。需要补验时另查测试授权 |
| `--skills` 或 `--match-skills` | 发现 `.agents/skills/<name>/SKILL.md` 和 `skills/<name>/SKILL.md`。后者只展示至多 3 个匹配项。模型可调用 `load_skill`，正文不会自动作为脚本执行 |
| `--memory-tag-pairs` | 在正常记忆检索基础上，以题面命中两个独立标签为补充信号。需启用记忆并提供复核库 |

**探索与复核默认关闭。** 要启用，在第 1 节首次 `run` 命令末尾追加所选参数。复核不依赖 `--completion-hint`。主任务、助手和重试共享额度。25 步任务若双路用满 4 步、复核用 1 步，最多剩 20 步给主任务。具体条件见[协作实测](decisions/06-coordination.md)。项目技能示例见 [package-review](../examples/skills/package-review/SKILL.md)，早期单路探索等对照见[历史报告](../benchmarks_real/results/20261214/REPORT.md)。

## 5. 让 Agent 根据证据收尾

主动提示、需求核对和尾段预算提示默认关闭。`run` 和 `eval` 使用相同的判定逻辑。运行时只能看公开证据，隐藏测试在 Agent 退出后由评测器注入。历史数据见[收尾策略对照](../benchmarks_real/results/20261215-closeout/REPORT.md)和[首次编辑检查的配对实验](../benchmarks_real/results/20261215-coverage/REPORT.md)。

| 开关 | 触发条件与行为 | 保留的限制 |
|---|---|---|
| `--completion-hint` | 成功修改后，局部自测通过时按权限复核默认 pytest。默认自测已通过时直接核对需求。符合条件时每个版本最多提示一次交卷 | 收到提示后仍可继续修改。模型发出最终回答时仍需独立验收 |
| `--coverage` | 每轮向模型展示需求与证据。评测任务可在 `task.json` 的 `requirements` 提供用于验收的公开节点 | 没有映射会按句提取原需求，最多展示 16 条，只供提醒 |
| `--early-coverage` | 同时开启需求覆盖，首个有成功编辑的完整轮次结束后先检查一次 | 最后一轮没有后续提示机会，仍按终态检查。之后恢复原有触发条件 |
| `--requirements PATH` | 单次 `run` 读取非空 JSON 数组，自动开启覆盖策略 | 只接受公开的相对路径和函数级 pytest 节点 |
| `--tail-budget fixed` | 剩余 3 步以内按当前状态提示 | 固定阈值可作后续对照 |
| `--tail-budget adaptive` | 结合剩余步数、累计费用和当前验证状态决定提示时间 | 不额外增加模型轮次，保留最后一步编辑机会 |

用源码附带的 INI 题验证两条公开需求。把下列 JSON 以 UTF-8 保存为第 1 节创建的 `.tmp_sandbox/work/requirements.json`。以下是独立的新任务，会调用 DeepSeek 并产生费用。

```json
[
  {"id":"quote","text":"保留双引号内的 #","tests":["tests/test_parser.py::test_preserves_hash_inside_double_quotes"]},
  {"id":"equals","text":"保留值中的等号","tests":["tests/test_parser.py::test_preserves_equals_signs_in_values"]}
]
```

```powershell
teloop run --repo benchmarks/task_02_ini_parser --provider deepseek --model deepseek-flash --task "修复 INI 引号和等号处理，跑公开测试。" --requirements .tmp_sandbox/work/requirements.json --completion-hint --tail-budget adaptive --no-memory --max-steps 16 --max-requests 16 --max-output-tokens 1024 --sandbox docker
```

### 清单在什么时候会阻止提交

清单由任务提供方维护。一项可映射多个公开 `test_*.py::test_*` 函数，不能填隐藏测试或 pytest 参数。参数化函数可在同一条需求里用 `instances` 列出所有函数的完整预期节点 ID。缺失、多出或重复的实例都会阻止通过。未冻结预期时，`observed_only` 只说明实际跑过的范围，详见[公开证据对照](decisions/03-evidence.md)。下面的[超长序列任务](../benchmarks_real/closeout/01/requirements.json)同时保留自动和人工核对项。

```json
[
  {"id":"hash","text":"等价序列的哈希与内置 range 一致","tests":["requirements_public/test_requirements.py::test_hash_contract"]},
  {"id":"space","text":"不展开整个序列","tests":[]}
]
```

每个成功的写操作递增版本号并清空旧证据。同一轮先测后改，刚才的结果也会失效。修改后首次成功自测、默认验收通过的交卷或预算耗尽后的成功补验都可触发检查。启用主动复核时，如果局部自测通过但默认验收失败，会先反馈失败。同版检查结果复用，正式交卷仍重新运行默认验收。清单和证据会进入检查点，续跑需要保持原策略和清单不变。

空正文且没有工具调用的响应、因长度上限中断的无工具回答，都记为 `invalid_submission`。它们占用实际步数与费用，计入连续协议错误上限，不进入提交验收。模型只发出合法工具调用时允许正文为空。编辑后净改动归零时，主动提示会提醒复核原问题，避免把“写过文件”误判为有可交付改动。

| 状态 | 含义 | 能否交卷 |
|---|---|---|
| `pending` | 当前版本尚未检查 | 先运行对应检查 |
| `verified` | 当前版本的映射节点全部通过 | 该项满足 |
| `failed` | 至少一个断言失败 | 拒绝交卷并反馈缺口 |
| `unverified` 且有映射 | 跳过、拒绝授权、节点缺失、未正常收集或报告不可用 | 拒绝交卷，按原因处理 |
| `unverified` 且无映射 | 需要人工确认 | 允许交卷，在回答中列出待核对项 |

### 怎么读预算和指标

自适应策略取剩余步数与按历史平均费用估算可用步数的较小值。尚无成功修改时余 6 步开始聚焦，存在失败时余 4 步提醒修复，已有编辑待验时余 3 步提醒验证，具备交卷条件时余 2 步提醒总结。同一版本同一阶段不持续追加相同提示。费用估计不能保证下一次调用的精确价格，原有费用、步数和循环保护仍然生效。

`completion_decision` 记录当前阶段，`review_feedback` 记录局部成功后默认复核失败，`completion_hint` 和 `budget_hint` 记录实际提示，`coverage_board` 与 `coverage_check` 区分清单展示和执行，`public_check` 标记检查发生在主动复核、交卷还是到限补验。普通评测报告分别统计最终通过、正常交付、正常交卷后隐藏失败、单次通过消耗以及验证耗时。稳定通过后的用量和回归必须重建历史代码版本，详见[离线复验脚本](../scripts/closeout_audit.py)。

**判断下一次请求为什么没发出去。** `--max-steps` 限逻辑步，`--max-requests` 限物理请求，`--max-output-tokens` 限单次输出。独立运行用 `AGENT_MAX_COST_USD` 设置美元上限，缺省 0.50。服务和托管创建可传 `--max-cost-usd`。旧的 `stop_reason=max_cost` 也可能是用尽次数，优先看 `limit_reason` 中的 `request_limit`、`cost_limit`、`step_limit` 等具体原因。

| 要核对的事 | 去哪里看 |
|---|---|
| 调到了哪个型号 | 对照事件的 `requested_model`、`usage.served_model` 和 `model_mismatch`。未回报型号时无法确认。核对计价来源与 `pricing_digest` |
| 用了多少 | `budget.physical_requests` 含重试。看 `total_tokens` 和 `total_cost_usd` 核对已报告的 Token 和已计费用。缓存命中单列，不能再加一遍 |
| 还有多少不确定 | `unknown_requests` 记录结果未明的请求。还要留意 `missing_usage_requests` 和 `unpriced_requests`。`reserved_cost_usd` 是预留，不能当成实付，也不能把未决记成免费 |

本机只做[准入检查](decisions/04-budget.md)时，按 Flash 配置的峰值费率、1,048,576 输入上界、1,024 助手输出上限，每路首请求预留 0.3158016 美元。另给主任务保留 20%，总额 0.50 时双路返回 `main_reserve`，1.00 时通过初检。两次检查都没有发送请求。提高上限会增加可用额度，实际消耗要看返回用量和账单。真实 Click 任务的未决请求及停止原因见[第 8 阶段验收记录](decisions/08-acceptance.md)。

## 6. 同机托管与网页审批

网页自动登录后，点击右上角“后台任务”，或写好说明后从“自动协作”选择“转到后台…”。普通聊天无需后台任务。下面的示例为同一网页指定 INI 样例和 Docker 上限。请先按[安装和配置](#安装和配置)准备模型密钥和镜像。修改服务参数时先关闭当前服务。

```powershell
teloop web --repo "ini=benchmarks/task_02_ini_parser" --provider deepseek --model deepseek-flash --sandbox docker --max-steps 20 --max-requests 20 --max-output-tokens 1024 --max-cost-usd 0.50
```

只有启动服务的人传入真实路径。重复 `--repo 别名=路径` 可登记多个仓库，`--allow-model 提供方=型号` 可登记其他型号。客户端只选已登记的别名和型号，不能放宽服务上限或把要求 Docker 的任务改成本地执行。原目录身份改变后，同名别名也不能沿用原授权。

### 配对与创建

日常使用无需手工配对。需要在其他浏览器登录时，在同一目录、同一环境下另开终端。下面的命令只读能力和历史、签发一次性配对码，不发模型请求。

```powershell
teloop managed capabilities
teloop managed list
teloop managed pair
```

打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)，只在此页面输入配对码。默认 120 秒内可用一次，失效后重新运行 `pair`。浏览器用会话 Cookie，CLI 直接读取服务创建的私有凭据，两者无需互传。自定义连接时把参数放在子命令前，如 `teloop managed --url http://127.0.0.1:8000 --credential-path runs/.private/cli.token list`。只在受信任的本机账户下使用，不共享凭据、不转发到公网。

网页创建和下面的 CLI 创建选一个即可。**这一步会调用模型。** 示例保留项目规则，关闭历史经验，pytest 各用途逐次询问。

```powershell
$key = [guid]::NewGuid().ToString('N')
$job = teloop managed create --key $key --repo ini --mode dev --sandbox docker --task "修复 INI 引号和等号处理，跑公开测试。" --provider deepseek --model deepseek-flash --max-steps 16 --max-requests 16 --max-output-tokens 1024 --no-lessons | ConvertFrom-Json
$id = $job.run_id
teloop managed status $id
teloop managed watch $id --after 0
```

把 `$key` 和运行 ID 记在本机。若创建响应中断，重用原键和完全相同的创建参数，避免重复创建和计费。改参数复用旧键会收到 409。网页创建后也可用 `list` 查 ID。停止 `watch` 只断开订阅，在网页或另一个终端处理审批。重连同一尝试时，`--after` 填最后确认的序号。`events 运行ID --after N` 可分页补读。历史清理后遇到 410 或 reset，重新查详情，已清理的事件无法重建。

### 谁能批准、怎样取消和续跑

预授权只在创建时按需要给出。托管 `--auto-approve-pytest` 只覆盖 `self_test` 自测。若也允许正式提交验收，用 `--pytest-scope self_test --pytest-scope submission`。其余用途是 `proactive` 主动收尾、`limit` 到限补验、`requirement_coverage` 逐项核验、`review` 独立复核。受控命令仍要求开发模式、Docker、自测预授权和 `--allow-commands`。

用 `teloop managed status $id` 查最新尝试的 `allowed_actions`。下表省略前缀 `teloop managed`。将 G、V 换成刚核对的 `generation`、`state_version`，审批和操作 ID 分别取 `approval.approval_id` 与 `operation.id`。每次操作后重新读取状态。遇到 409 时核对最新版本、用途和候选，不直接重放旧决定。

| 当前状态或意图 | 命令与结果 |
|---|---|
| `waiting_approval` | `decide $id --generation G --state-version V --approval-id 审批ID --allow`。拒绝用 `--deny`。默认 300 秒后失效，旧批准不能用于后续请求 |
| 主动停止 | `cancel $id --state-version V`。等待服务回收资源。已取消的任务不能续跑 |
| `needs_reconciliation` | `resolve $id --op-id 操作ID --generation G --state-version V --action 决定`。核实计费和副作用后，模型结果未明可选 `retry`，测试可选 `discard`。也可 `terminate` 终止，其他外部操作只允许终止 |
| `interrupted` | `resume $id --state-version V --key 新键`。续跑产生新 ID 并增加代次，根任务不变。用新 ID 从 `--after 0` 订阅。重试这次续跑应复用同一新键 |
| `finished` 且允许 `finalize` | `finalize $id --state-version V`。核对已冻结终态并补交付，不重新执行模型和工具 |

### 下载、预演与确认写回

先查看 `status` 的验收结果和 `artifacts`。有补丁和清单时，可先下载两件产物留档。下载核对摘要和长度，拒绝覆盖已有文件。将 `$id` 设为产生补丁的尝试 ID。

```powershell
$detail = teloop managed status $id | ConvertFrom-Json
$patch = ($detail.artifacts | Where-Object kind -eq 'patch').artifact_id
$manifest = ($detail.artifacts | Where-Object kind -eq 'manifest').artifact_id
$dest = (New-Item -ItemType Directory -Path ('runs/review-' + [guid]::NewGuid().ToString('N'))).FullName
teloop managed download $id --artifact-id $patch --out "$dest/solution.patch"
teloop managed download $id --artifact-id $manifest --out "$dest/solution.patch.json"
Get-Content -LiteralPath "$dest/solution.patch" -Encoding UTF8
$preview = teloop managed preview $id --artifact-id $patch | ConvertFrom-Json
$preview
```

核对原仓位置、补丁和预演结果。只有决定写回登记目录并拿到 `preview_id` 后，才在同一终端确认。默认有效期 120 秒，重新预演会使旧授权失效。

```powershell
teloop managed apply $id --artifact-id $patch --preview-id $preview.preview_id --confirm
```

原仓在预演后发生漂移时，服务会返回 409 和 `drift`，保留用户修改，仍可下载补丁人工合并。确认时连接中断，先查详情和目标文件再决定是否重新预演。网页沿用相同的授权和冲突检查，见[同机客户端实测](decisions/07-cli.md)。

## 7. 只读 MCP 与项目经验

### 怎样选择外部工具

默认使用进程内工具。给 `run` 或 `managed create` 加 `--use-mcp` 可启用内置的 `read_file`、`grep` 只读桥。需要外部服务时，先由本机管理员检查程序和依赖，准备单独的 JSON 文件。顶层 `servers` 数组的每项包含唯一 `id`、绝对路径 `command`、固定 `args` 和按工具名授权的 `permissions`，权限值只接受 `read_only`。需要传入工作副本时使用独立参数 `{workspace}`，不要传入原仓路径或密钥。

| 使用方式 | 登记和探测 | 启用 |
|---|---|---|
| 独立运行 | `teloop doctor --mcp-config 路径 --probe-mcp` | 给 `run` 同时加 `--mcp-config 路径 --mcp-server 服务ID` |
| 同机托管 | 启动服务时加 `--mcp-config 路径`，客户端运行 `teloop managed capabilities --probe-mcp` | 给 `managed create` 加 `--mcp-server 服务ID`，或展开后台运行的“工具、项目规则与经验” |

不加 `--probe-mcp` 只查看登记信息。主动探测会在空副本启动程序，即使成功也不能说明模型调用过它。详情可分别核对已装配和实际派发的工具。外部程序以本机账户运行，只读授权无法隔离恶意进程。服务清单变化可能阻止续跑，详见[MCP 权限与三种读取方式实测](decisions/07-mcp.md)。

### 何时让下一次任务使用经验

选中自己已结束且有可核实公开失败的托管尝试。以下只生成候选和查看清单，不自动批准。

```powershell
teloop managed propose $id
teloop managed lessons
```

核对脱敏内容、来源和失败时的版本。使用 `teloop managed review-lesson 经验ID --version V --action approve` 批准，驳回用 `reject`，停用已批准条目用 `disable`。V 取经验当前版本。只有同一用户、同一登记仓库、不同根任务且不重复题面的已批准条目才有机会被选中。独立 CLI 使用的本地 JSONL 不自动导入托管库。

`--no-lessons` 保留项目规则，`--no-memory` 同时关闭规则和经验。初次启动冻结可用经验，新增条目留给新任务。停用可能阻止旧任务续跑，已发送的内容无法撤回。详见[经验审核与续跑实测](decisions/07-lessons.md)。

## 8. 离线复算与新评测的边界

在**源码根目录**按 [README 第 5 节](../README.md#5-快速复现与离线核验) 复算历史统计，或只核对以下三项。它们不启动模型或 Docker，不要求本地上游仓库缓存。

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONPATH = (Resolve-Path src).Path
python -m scripts.frozen_suite --check
python -m scripts.blind_suite --check
python -m scripts.study_report frozen history
```

前两项校验冻结归档，第三项核对历史 450 条记录，其中真实仓库的 284 条可用于分层比较。原 20 题保留历史口径，新协议把它们作为诊断集，另用 24 道确认题。160 份诊断配置和 216 份确认配置共 376 份零发送预演，用于验证评测流程，不能据此推算提分或真实模型费用。要核对正常交卷、补丁回放、公开和隐藏验收，分别见[运行协议](decisions/08-protocol.md)、[评分](decisions/08-scoring.md)、[统计](decisions/08-statistics.md)与[脚本索引](../scripts/README.md)。

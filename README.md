<div align="center">

<img src="docs/assets/teloop-logo.svg" width="154" alt="teloop 手绘双环与纸飞机">

# teloop

**简体中文** · [English](README.en.md)

**一个在本机运行的 AI 助手**

你可以让 teloop 对照资料写一份初稿，也可以让它看项目、改代码、跑测试。

[快速开始](#快速开始) · [能力账本](#能力账本) · [分层架构](#分层架构) · [实验结果](#实验结果)

</div>

## 为什么做 teloop

> 现在只有三个人参加了，刚才那份读书会流程怎么改？

在网页上排好时间表，换到终端也能接着聊。同一个工作目录下，两边都能找到之前的对话和草稿。

> 刚才那个函数，只改说明，别动逻辑。改完跑一下对应的测试。

teloop 在副本里改文件，你可以照常在编辑器里写代码。等你看完差异，点「确认写回」，teloop 会再检查一遍工作目录。如果发现你也改过文件，它就会停下来，避免覆盖你的改动。

在我们跑过的 [20 道仓库修复题](#实验结果)里，有 4 题通过了助手自己选的测试，却没通过独立验收。看到「测试通过」时，可以展开操作记录，看看它到底测了什么。退出码和原始输出也在里面。

## 使用场景

<table>
<tr>
<td width="50%" valign="top"><strong>通用 · 三个人的读书会</strong><br>45 分钟怎么安排？只有三个人，还要分组讨论吗？</td>
<td width="50%" valign="top"><strong>Coding · 给函数换一段中文说明</strong><br>保留原来的逻辑，改完跑一次 pytest，查看测试输出。</td>
</tr>
<tr>
<td valign="top"><a href="docs/assets/chat-reading.png"><img src="docs/assets/chat-reading.png" alt="仅聊天模式下的读书会时间表和第二轮建议"></a></td>
<td valign="top"><a href="docs/assets/chat-evidence.png"><img src="docs/assets/chat-evidence.png" alt="读取两个文件、修改草稿、测试通过，等待确认写回"></a></td>
</tr>
</table>

<details>
<summary>安排读书会、核对两张表时，分别怎么问</summary>

左图的两条消息都用「仅聊天」发送。

> 第一次组织读书会，怎么安排 45 分钟？用表格给我三个环节，写清时间和做法。
>
> 如果只有三个人，怎么让大家都开口？给我两条简短建议。

原来的安排是 5 分钟破冰、30 分钟共读、10 分钟收尾。考虑到只有三个人，助手建议省去分组，轮流发言，每人两分钟，主持人最后说。两轮对话都没用到项目工具。

核对表格时，可以把选中的文本附在消息里，也可以切到「只读项目」，授权助手查找文件。拿仓库里的 [G17 退货核销](benchmarks_general/v1/tasks/task_g17/task.json) 举个例子。

> 读 benchmarks_general/v1/tasks/task_g17/acceptance 里的核销规则、销售明细和退货明细。找一笔需要跨批分摊的退货，列出退货行号、对应的销售行号、分摊件数和未核余额，并说明依据。先不改文件。

总额对得上，批次也可能分错。让助手给出行号，方便对照[销售记录](benchmarks_general/v1/tasks/task_g17/acceptance/sales.csv)和[退货记录](benchmarks_general/v1/tasks/task_g17/acceptance/returns.csv)逐笔核查。这里只查一笔退货，G17 的完整要求见题面。

</details>

<details>
<summary>查看代码改动和测试结果，再决定是否写回</summary>

右图来自一个 Python 示例项目。在「自动协作」里试这条消息时，记得换成自己项目里的文件路径。

> 看一下 sample/simple.py，把函数说明改成简明中文，保留行为，跑 tests/test_simple.py。简述修改和结果。

第一次访问目录时，teloop 会先征得你的同意。这次助手读了实现和测试文件，在副本里改了 `add_one` 的文档字符串，函数体里的 `return number + 1` 原样保留。

运行 pytest 需要单独确认。图里的退出码是 0，输出为 `1 passed`，这次只测了一个用例。

点「查看修改」对照原文，再决定写回还是放弃。想再改几处，也可以在原对话里接着说。

</details>

<details>
<summary>关掉网页后，让任务在后台继续跑</summary>

![左侧是读书会对话，右侧是独立运行的代码任务、用量和待写回补丁](docs/assets/chat-tasks.png)

左边在聊读书会，右边是另一个已经跑完的代码任务。

选择「转到后台…」时，**只有输入框里的文字会带过去**。后台任务看不到之前的对话、附件和未写回的草稿，文件路径和具体要求要写在这条消息里。

核对仓库、模型和预算后启动任务。只要本机服务还在运行，关掉网页也没关系。回来后打开「后台任务」，就能查看进度、处理审批、下载补丁。

如果服务中断，符合恢复条件的任务可以从检查点继续。需要重新登录时，在原目录运行 `teloop managed pair` 获取一次性配对码。

</details>

## 快速开始

需要 [Python 3.11+](pyproject.toml)、Git 和模型服务的 API Key。下面用 PowerShell 安装。已经克隆过仓库的，可以在项目根目录只执行最后两行。

```powershell
git clone https://github.com/Wrestle7/teloop.git
cd teloop
python -m pip install -e ".[service]"
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

打开 `.env`，填好 `DEEPSEEK_API_KEY`。[配置模板](.env.example) 默认用 `deepseek-flash`，也列出了 Qwen、豆包和硅基流动的配置。保存后运行下面这条命令。

```powershell
teloop web
```

浏览器会自动打开[对话页](http://127.0.0.1:8000)。使用时别关掉启动服务的终端。要停止服务，按 `Ctrl+C`。在 Windows 上也可以双击 [teloop-web.cmd](teloop-web.cmd) 启动。

> 网页服务只监听本机回环地址。使用云端模型时，消息、附件、经你授权读取的文件内容和工具输出都会发给模型服务商。请勿把密钥发到对话里，也不要提交 `.env`。

<details>
<summary>打开自己的项目</summary>

![新版网页首页，输入框下方提供整理思路、起草文稿和阅读项目三个示例](docs/assets/chat-home.png)

默认工作目录就是启动服务时所在的目录。要换项目，先停止服务，再回到放有 `.env` 的目录，运行 `teloop web --workspace ../my-project`。聊天和读文件都不需要 Docker。

</details>

<details>
<summary>在终端里继续上次的对话</summary>

网页上按 `Ctrl+K` 可以搜索对话标题。终端里用 `teloop` 新开一段对话，用 `teloop -c` 继续当前目录下最近的一段对话。要找更早的记录，用 `teloop -r` 从列表里选。

![按读书会搜索当前目录下的两段对话](docs/assets/chat-history.png)

| 操作 | 网页 | 终端对话 |
| --- | --- | --- |
| 聊天或添加文本附件 | 仅聊天、附件按钮 | `/chat`、`/file 路径` |
| 只看文件 | 只读项目 | `/read` |
| 改文件、跑测试 | 自动协作 | `/auto` |
| 查看和处理草稿 | 查看修改、确认写回、放弃草稿 | `/diff`、`/apply`、`/discard` |
| 查找对话 | 历史对话 | `/sessions` 列出对话，`/history` 查看当前对话的消息 |
| 收回目录授权 | 工作目录菜单 | `/revoke` |

teloop 默认把对话、附件内容和草稿以明文保存在 `~/.teloop/chat.sqlite3`。要换存储目录，可以设置环境变量 `TELOOP_HOME`。目录授权只对当前进程中的这段对话有效。重启后再访问项目，teloop 会重新询问。

</details>

<details>
<summary>第一次在对话里跑 pytest，先构建 Docker 镜像</summary>

启动 Docker，在 teloop 仓库根目录构建[测试镜像](Dockerfile.sandbox)。写回草稿还需要 Git。

```powershell
Get-Content -Raw -Encoding UTF8 Dockerfile.sandbox | docker build -t agent-harness-sandbox:py311 -
```

在「自动协作」里，助手可以查看目录、搜索和读取文件、新建或修改文本。每次运行 pytest 都要单独征得你的同意。对话工具不能执行任意 Shell 命令、删除或重命名文件、切换分支或自动解决 Git 冲突。

</details>

## 能力账本

能力名称链接到源码，说明里附有相关测试。网页服务启动后，在同一目录另开终端运行 [`teloop managed capabilities`](src/agent_harness/server/v2.py#L132)，可以查看本机配置的模型、仓库、预算上限和协作选项。

| 能力 | 状态 | 说明 |
|------|------|------|
| [多轮对话](src/agent_harness/conversation.py#L123) | ✅ 已实现 | 在同一个工作目录里，网页和终端都能[继续上次的对话](tests/test_chat.py#L88) |
| [文本附件](src/agent_harness/terminal.py#L73) | ✅ 已实现 | 用 `/file` 给下一条消息附上文本，发送前会检查[文件路径和文本长度](tests/test_chat.py#L73) |
| [只读项目分析](src/agent_harness/project_chat.py#L185) | ✅ 已实现 | 授权后可以查看目录、搜索和读取文件，[不能改文件或跑测试](tests/test_project_chat.py#L44) |
| [副本草稿](src/agent_harness/project_chat.py#L60) | ✅ 已实现 | 在副本里新建或修改文本，下次打开对话还能[接着改草稿](tests/test_project_chat.py#L78) |
| [写回保护](src/agent_harness/project_chat.py#L83) | ✅ 已实现 | 写回前检查草稿版本和原目录是否有变化，发现冲突就[保留你的改动](tests/test_project_chat.py#L101) |
| [Docker 测试沙箱](src/agent_harness/sandbox/docker.py#L189) | ✅ 已实现 | 首次使用前先构建镜像。每次运行 pytest 都需确认，容器[断网并限制资源用量](tests/test_docker_sandbox.py#L26) |
| [执行预算](src/agent_harness/runtime/budget.py#L99) | ✅ 已实现 | 执行步数和模型请求次数分开计算，[重试也会占用请求额度](tests/test_budget_ledger.py#L128) |
| [后台任务](src/agent_harness/server/v2.py#L220) | ✅ 已实现 | 只要服务还在运行，关掉网页后任务会继续。重连后能[补看这段时间的记录](tests/test_v2_api.py#L249) |
| [计划更新](src/agent_harness/plan/state.py#L118) | ✅ 已实现 | 独立运行和后台任务都能[调整计划并记录变更](tests/test_plan_and_memory.py#L66)，一次只能把一项标为「进行中」 |
| [只读 MCP](src/agent_harness/runtime/executor.py#L363) | ✅ 已实现 | 独立运行和后台任务可选用内置的 MCP 工具[搜索和读取文件](tests/test_mcp_bridge.py#L135) |
| [通用任务验收](scripts/general_bench.py#L250) | 🔧 部分实现 | 评分器能检查数据、结构和[引用是否支持结论](tests/test_general_bench.py#L78)。文章是否好读、论证是否充分，仍需人工判断 |
| [中断恢复](src/agent_harness/server/service.py#L285) | 🔧 部分实现 | 符合条件的后台任务能[从检查点继续](tests/test_managed_service.py#L307)，还没确认的操作可能会再执行一次 |
| [多智能体协作](src/agent_harness/loop/explorer.py#L204) | 🔧 部分实现 | 两个助手可以分别查阅文件。角色和流程固定，[复核改动](src/agent_harness/loop/review.py#L138)前需满足[验收条件](tests/test_collaboration_evidence.py#L189) |
| 动态 DAG 调度与失败重规划 | 📋 规划中 | 计划按依赖关系安排任务。某一步失败时，只重新安排受影响的步骤。尚未实现 |

## 分层架构

「仅聊天」会把消息直接发给模型。读文件、改代码时，teloop 会进入 `AgentLoop`，也就是用 Python 和 asyncio 实现的工具调用循环。项目对话和后台任务共用这段代码，权限、工具和预算各自设置。

图中实线表示调用，虚线表示保存或恢复状态。

```mermaid
flowchart TB
    subgraph UI["01　交互层"]
        T["网页对话 · 终端对话"]
        B["后台面板 · 托管命令行"]
    end
    subgraph SERVICE["02　会话与任务层"]
        C["Conversations · 多轮对话"]
        M["ManagedRunService"]
    end
    subgraph RUN["03　执行层"]
        P["ProjectTurn · 授权与草稿"]
        R["open_run · 任务环境"]
        A["AgentLoop · 工具调用循环"]
    end
    subgraph IO["04　模型与工具层"]
        L["模型接口"]
        F["副本中的文件工具与 pytest"]
    end
    subgraph STATE["05　状态存储层"]
        H[("对话与草稿")]
        D[("任务记录与检查点")]
    end
    T --> C
    B --> M
    C -->|仅聊天| L
    C -->|项目协作| P
    M --> R
    P --> A
    R --> A
    A --> L
    A --> F
    C -.-> H
    M -.-> D
    classDef unit fill:#fffefa,stroke:#b7a99b,color:#39342f
    classDef core fill:#feebdf,stroke:#b65030,color:#7d341e
    classDef state fill:#e9f4ed,stroke:#739982,color:#294f40
    class T,B,C,M,P,R,L,F unit
    class A core
    class H,D state
    style UI fill:#fbf9f4,stroke:#d9cfc1,color:#534237
    style SERVICE fill:#fbf9f4,stroke:#d9cfc1,color:#534237
    style RUN fill:#fff6ef,stroke:#d69b7b,color:#843e24
    style IO fill:#fbf9f4,stroke:#d9cfc1,color:#534237
    style STATE fill:#f2f8f5,stroke:#a0bcac,color:#325541
```

网页对话和后台面板共用一个 FastAPI 服务，各自保存进度。对话里保存的是消息和没写回的草稿。后台任务还要记录哪些操作已经批准、预算还剩多少。网页断线后重新连接，可以补读这段时间的记录。

从[网页](src/agent_harness/server/chat.py#L116)或[终端](src/agent_harness/terminal.py#L151)发出的消息，都由对话模块根据[当前模式](src/agent_harness/conversation.py#L206)决定是否[调用项目工具](src/agent_harness/project_chat.py#L280)。网页会逐行接收回复和工具执行进度。

后台任务由[任务服务](src/agent_harness/server/service.py#L385)启动。它先准备[运行环境](src/agent_harness/runtime/executor.py#L318)，再进入[执行循环](src/agent_harness/loop/engine.py#L317)。后台面板通过 [SSE](src/agent_harness/server/v2.py#L220) 接收进度更新。

## 实验结果

这两次实验的题目、模型和请求上限都不同，分数不能直接比较。每道题都有公开检查和隐藏检查。即使助手用完了请求额度，已经写好的答案仍可能通过两项检查。开发集把这类情况和正常结束的任务分开统计。

### 中文开发集 · 30 题

[开发集 v1](benchmarks_general/v1/README.md) 有 24 道通用题，要求提交能逐项核对的表格、文稿或结构化数据。另外 6 道编程题都需要改动多个文件。

这次用的是 `01f7b34` 版 teloop 和 `deepseek-flash`，温度设为 0。每题只跑一次，最多执行 20 步、请求模型 10 次，每次最多输出 1,536 tokens。

| 类型 | 通过公开检查 | 两项都通过 | 两项都通过且正常结束 | 模型请求次数 | 总 tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| 通用 | 9/24 | 3/24（12.5%） | 2/24 | 221 | 1,144,776 |
| Coding | 5/6 | 1/6（16.7%） | 1/6 | 48 | 243,701 |

14 份答案通过了公开检查，其中 10 份没通过隐藏检查。两项都通过的是通用题 G02、G04、G07 和编程题 C04。

在一项单独的[评分器测试](tests/test_general_bench.py#L78)里，我们把答案中的两段引文对调了。引文都是真的，文件格式也没变，公开检查照样通过。隐藏检查发现，两段引文都放错了地方，无法支持对应的结论。

这轮有 10 题正常结束，14 题用完了请求额度，6 题因重复操作而停止。G07 用完了额度，留下的答案通过了两项检查。

数据来自本地的逐题验收记录。仓库里有[题目和运行命令](benchmarks_general/v1/README.md)以及[评分器的验证方法](benchmarks_general/v1/verification.md)，原始日志未公开。这次只跑了开发集，没用 [A、B 留出集](benchmarks_general/README.md)。

### 开源仓库修复 · 20 题

[20 道修复题](benchmarks_real/SOURCES.md) 改编自 more-itertools、Click 和 packaging 里实际出现过的问题。题面和验收用例由本项目编写。

三个客户端都用 `deepseek-chat`，温度设为 0，每题最多请求模型 25 次。可用的 5 个仓库工具和 Docker 验收环境也都相同。

| 客户端 | 两项都通过 | 模型请求次数 | 总 tokens | 自测次数 | 最后一次修改后自测通过、独立验收失败 |
| --- | ---: | ---: | ---: | ---: | ---: |
| teloop | 13/20 | 311 | 4,861,123 | 74 | 4 题 |
| Kimi Code CLI 2.10.0 | 14/20 | 276 | 7,330,565 | 34 | 3 题 |
| OpenCode 1.18.32 | 13/20 | 299 | 5,093,642 | 33 | 2 题 |

teloop 一共跑了 74 次自测。复查补丁时，可以先看最后一列的 4 道题。把助手最后跑的用例和题目要求放在一起，就能逐项查出哪些情况没测到。

这次只测了 20 题，指定工具和请求额度也改变了各客户端的默认工作方式。这组分数只反映它们在上述条件下的表现。

[逐题数据与汇总](benchmarks_real/results/20261215/support.json) · [实验设计与取舍](docs/design_decisions.md) · [停止条件实验](benchmarks_real/results/20261215/REPORT.md)

## 开发与验证

在仓库根目录安装开发依赖，运行对话、草稿和网页资源相关的测试。最后一条命令会根据仓库里的数据重新计算 20 道修复题的成绩。这几条命令默认都不会调用模型。

```powershell
python -m pip install -e ".[dev,service]"
python -m pytest -q tests/test_chat.py tests/test_project_chat.py tests/test_console_assets.py
python -m scripts.decision_report
```

运行 `python -m pytest -p no:cacheprovider -ra tests` 可以测试整个项目。其中一部分用例需要 Docker。用真实模型做评测会消耗 API 额度，运行前请检查预算。

[使用手册](docs/agent_workflow.md) · [工程决策与验收记录](docs/decisions/README.md) · [问题复盘](docs/notes/failures.md) · [仓库题实验方法](benchmarks_real/EXPERIMENTS.md) · [持续集成](https://github.com/Wrestle7/teloop/actions/workflows/ci.yml)

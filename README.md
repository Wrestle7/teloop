<div align="center">

# teloop

跑在自己电脑上的本地 AI 助手。打开网页或终端就能直接聊天、写东西；需要改项目时，先在隔离副本里改出草稿、按确认跑测试，看清差异再写回原目录。耗时长的任务可以直接转到后台继续跑，关掉网页也不中断。

[![CI](https://github.com/Wrestle7/teloop/actions/workflows/ci.yml/badge.svg)](https://github.com/Wrestle7/teloop/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)](pyproject.toml)

<img src="docs/assets/chat-home.png" width="100%" alt="teloop 对话网页首页">

</div>

---

## 解决哪些实际问题

把 AI 接到本地项目时，常会遇到几件麻烦事：

- 只想聊几句、整理提纲或顺手看个仓库，不想先配容器和一堆前置步骤。
- 让它帮忙改代码时，担心把工作区里还没提交的修改直接覆盖掉。
- 让它跑测试时，不确定它有没有改测试文件、执行了什么命令，或者测试刚过其实漏了边界。
- 跑得久一点的任务中途断了，或者浏览器关了，不想从头重新跑一遍。
- 各种压缩、记忆、多助手协作策略，不确定在真实项目里到底有没有用。

`teloop` 把日常对话、副本改写、后台任务和评测实验做在了同一个本地服务里：平时打开就能聊，动文件前先问你、改完先存草稿看差异再写回，需要后台跑就在同一页面一键转入后台，没测出稳定收益的扩展默认关闭。

---

## 界面预览

聊天、改草稿和后台任务全部统一在同一个网页里，终端与网页按文件夹共享历史和草稿。

<table>
<tr>
<td width="50%"><b>日常对话与排版</b><br/>直接讨论思路、列计划、生成表格，不需要 Docker<br/><img src="docs/assets/chat-reading.png" alt="日常对话与排版"></td>
<td width="50%"><b>对话内读项目、改草稿与跑测试</b><br/>读取、修改草稿和测试输出都可展开核对，确认后才写回<br/><img src="docs/assets/chat-evidence.png" alt="对话内读项目、改草稿与跑测试"></td>
</tr>
<tr>
<td width="50%"><b>本机历史与搜索</b><br/>网页按 <code>Ctrl+K</code> 按标题搜索历史，与终端共享记录<br/><img src="docs/assets/chat-history.png" alt="本机历史与搜索"></td>
<td width="50%"><b>同一页面内的「后台任务」侧栏</b><br/>输入框选「转到后台…」或点右上角「后台任务」，关掉网页继续跑，随时回来审批、续跑和看补丁<br/><img src="docs/assets/chat-tasks.png" alt="后台任务侧栏"></td>
</tr>
</table>

---

## 快速开始

需要 **Python 3.11+**。平时聊天和看文件不需要 Docker；运行项目测试时需要 Docker，确认写回修改时需要 Git。

```powershell
git clone https://github.com/Wrestle7/teloop.git
cd teloop
python -m pip install -e ".[service]"
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

在 `.env` 里填入你自己的模型 API Key（支持 DeepSeek、Qwen、豆包、硅基流动等 OpenAI 兼容接口；不要把 `.env` 提交到 Git）。

### 打开网页或终端开始用

Windows 下配置好环境后，直接双击 [teloop-web.cmd](teloop-web.cmd) 打开网页（自动登录 `http://127.0.0.1:8000`，保留启动窗口，按 `Ctrl+C` 停止），或双击 [teloop.cmd](teloop.cmd) 进入终端。命令行用法：

```powershell
teloop web                                             # 打开网页（默认 http://127.0.0.1:8000）
teloop web --workspace ../my-project                   # 指定对话的工作目录
teloop web --repo "ini=benchmarks/task_02_ini_parser"  # 指定后台任务可选的仓库
teloop                                                 # 终端新对话
teloop -c                                              # 继续当前目录最近一次对话
teloop -r                                              # 列出历史并选择
teloop -p "解释一下 Python 的迭代器"                    # 单次提问
```

需要把当前任务放到后台慢慢跑时，在网页输入框写好说明，把「自动协作」切到「转到后台…」即可；之后关掉浏览器页面也不影响执行。如果会话过期需要重新登录，在项目目录运行 `teloop managed pair` 获取一次性配对码填入同一网页即可。

> 默认只监听 `127.0.0.1`，仅限本机访问，不要直接暴露到公网。

---

## 核心功能

- **网页与终端对话**：终端（`teloop`）和网页（`teloop web`）按文件夹共享历史和草稿，提供「自动协作」「只读项目」「仅聊天」三档权限。首次访问目录前会询问，之后随时可以收回。终端里的 `/auto`、`/read`、`/chat`、`/file`、`/history`、`/diff`、`/apply`、`/discard`、`/revoke` 与网页按钮一一对应。
- **隔离副本与安全写回**：所有改动只落在临时副本，不直接改原文件和 Git 暂存区。写回前展示 Diff 并核对原文件基线；如果对话期间你自己在编辑器里改过原文件，写回会自动停止。不开放任意 Shell；跑 `pytest` 每次单独确认，并在断网、只读的 Docker 容器里运行。
- **页内转后台与中断续跑**：同一网页里可直接把任务转到后台运行，只带入当前输入的任务说明，不混入聊天历史或未写回草稿；右上角「后台任务」侧栏与 `teloop managed` 命令行可同步看进度、处理审批、取消、续跑、下载补丁与预演写回。任务进度与预算按步落盘，中断后从检查点继续，不重复已完成的步骤。
- **按需开启的扩展与评测集**：支持只读 MCP 工具接入、读取项目内的 `AGENTS.md`、按需加载项目技能（`SKILL.md`），以及只读调查、改动复核、历史经验和收尾核对，默认全部关闭。仓库另附开源项目修复题和中文日常任务集，用来实测这些策略的实际效果。

---

## 功能状态

| 功能 | 状态 | 说明 |
|---|---|---|
| 网页与终端本机对话 | 默认可用 | 开箱即聊，不需要 Docker 或手动配对；按目录共享历史和草稿 |
| 目录授权、副本草稿与 Diff 写回 | 默认可用 | 保留原有未提交改动与暂存区；原文件变化时自动停止写回 |
| 本地进程树清理与 Docker 断网沙盒 | 默认可用 | 跑项目测试需先构建 `Dockerfile.sandbox` 镜像 |
| 页内转后台、后台任务侧栏与审批 | 默认可用 | 关掉网页继续执行，支持断线补读事件与限时预演写回 |
| 中断续跑与离线导出补丁 | 默认可用 | 绑定仓库与配置摘要，避免跨版本误恢复 |
| 上下文自动裁剪与重复读取保护 | 默认可用 | 避免长对话越滚越大或反复重读同一段代码 |
| 只读 MCP 工具接入 | 可选（默认关闭） | 支持内置与管理员登记的受信任只读 MCP 工具 |
| 辅助调查、改动复核、历史经验、项目技能、收尾核对 | 可选（默认关闭） | 已实现并通过测试；未测出跨任务稳定提分前不默认开启 |
| 文件删除 / 重命名、分支管理、自动解 Git 冲突 | 暂不支持 | 当前仅支持 UTF-8 文本新建与修改 |

---

## 常用配置

复制 `.env.example` 为 `.env`，按你使用的模型填写对应项即可：

```dotenv
# 默认模型提供方：deepseek / qwen / ark / siliconflow
AGENT_LLM_PROVIDER=deepseek

DEEPSEEK_API_KEY=your_api_key_here
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-flash

# 常用上限与沙盒设置
AGENT_MAX_STEPS=20
AGENT_MAX_COST_USD=0.50
AGENT_SANDBOX_MODE=local
```

对话记录、附件与草稿默认存在用户目录的 `.teloop` 里，可通过环境变量 `TELOOP_HOME` 改到其他目录。

---

## 技术栈

| 部分 | 使用技术 |
|---|---|
| 核心与运行时 | Python 3.11+、Pydantic v2、asyncio（未依赖外部编排框架） |
| 服务与存储 | FastAPI、Uvicorn、SSE、SQLite（`aiosqlite`）、`filelock` |
| 隔离与工具 | Docker 断网只读容器、Git 补丁核对、stdio MCP |
| 模型接入 | OpenAI 兼容接口（DeepSeek、自建 Qwen、方舟、硅基流动等） |
| 前端界面 | 原生 HTML / CSS / JavaScript（无需 Node 构建）、`markdown-it-py` |

---

## 文档

| 文档 | 内容 |
|---|---|
| [使用、后台任务与命令行手册](docs/agent_workflow.md) | 网页/终端操作、开发模式、断点续跑、配对审批与补丁写回 |
| [设计取舍与实验总结](docs/design_decisions.md) | 为什么用副本而不是 worktree、为什么不测试一绿就停等 10 项取舍 |
| [分阶段选型与验收记录](docs/decisions/README.md) | 后台面板实测、故障验收、跨平台测试与打包记录 |
| [开源项目评测集](benchmarks_real/README.md) | 真实开源仓库修复题、对照实验与历史报告 |
| [中文日常任务集](benchmarks_general/README.md) | 30 道开发题与独立留出评测说明（含编辑、排程、核销等非编程任务） |
| [踩坑记录与开源框架对照](docs/notes/failures.md) | 真实故障定位实录，以及与常见开源 Agent 的设计对照 |

---

## 本地测试

```powershell
# 构建断网测试镜像（Linux/macOS 用 docker build -t agent-harness-sandbox:py311 - < Dockerfile.sandbox）
Get-Content -Raw -Encoding UTF8 Dockerfile.sandbox | docker build -t agent-harness-sandbox:py311 -

# 运行测试（无 Docker 环境可加 -k "not docker"）
python -m pytest -p no:cacheprovider -ra tests
```

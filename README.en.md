<div align="center">

<img src="docs/assets/teloop-logo.svg" width="154" alt="The hand-drawn teloop double loop and paper plane">

# teloop

[简体中文](README.md) · **English**

**A local AI assistant for checking sources, drafting documents, and editing code**

Switch between browser and terminal. Review edits in a working copy before applying them to your project.

[Quick start](#quick-start) · [Capability ledger](#capability-ledger) · [Architecture](#architecture) · [Benchmarks](#benchmarks)

</div>

## Why teloop?

> Only three people can make it. How would you change the book club agenda we just put together?
>
> For that function we looked at, change just the docstring. Leave the logic alone and run the relevant tests.

Both requests depend on earlier messages. The second also sets a boundary on what the assistant can change. Four questions shaped how teloop handles this kind of work.

- **Do I have to repeat the context?** Add the new constraint in the same conversation. Switch to the terminal and you can still find the messages and drafts for that directory.
- **Can I compare two tables without granting access to a whole directory?** Attach just the text you want to share. Grant read-only access if you want the assistant to find the files itself.
- **What happens to my uncommitted edits?** The assistant works in a copy. If the original workspace changes before you apply the draft, teloop stops so you can review the conflict.
- **What does “tests passed” actually mean?** Expand the activity log to see the test target, exit code, and output. In our [20-task repository study](#benchmarks), four solutions passed their own tests but failed independent evaluation.

## Examples

<table>
<tr>
<td width="50%" valign="top"><strong>General · Plan a three-person book club</strong><br>Start with a 45-minute agenda. Then ask how to get everyone talking.</td>
<td width="50%" valign="top"><strong>Coding · Edit a docstring and run tests</strong><br>Inspect the code and tests, edit a copy, and check the actual pytest output.</td>
</tr>
<tr>
<td valign="top"><a href="docs/assets/chat-reading.png"><img src="docs/assets/chat-reading.png" alt="A book club schedule and follow-up advice for a group of three in chat-only mode"></a></td>
<td valign="top"><a href="docs/assets/chat-evidence.png"><img src="docs/assets/chat-evidence.png" alt="Two files inspected, a draft edited, and one test passed. The change still awaits approval."></a></td>
</tr>
</table>

The screenshots show the Chinese interface. The examples below translate the prompts and keep the original button labels so you can find them on screen.

<details>
<summary><strong>General tasks</strong> · Follow up on a plan or reconcile two tables</summary>

Choose **Chat only** (仅聊天) and send these two messages in the same conversation.

> I'm organizing my first book club. Can you split 45 minutes into three activities? Put the timing and instructions in a table.
>
> If only three people come, how can I get everyone talking? Give me two short suggestions.

The first reply sets aside 5 minutes for introductions, 30 for reading and discussion, and 10 to wrap up. The follow-up suggests skipping breakout groups, giving each person two minutes to speak, and having the host go last. Neither turn used project tools.

To try file analysis, open this repository in **Read-only project** mode (只读项目) and use the public materials from [G17, matching returns to sales](benchmarks_general/v1/tasks/task_g17/task.json).

> Read the allocation rules, sales, and returns in benchmarks_general/v1/tasks/task_g17/acceptance. Find a return that has to be split across multiple sales. Show the return row, the matching sale rows, the units allocated to each, and any unmatched balance. Explain your reasoning. Leave the files unchanged.

Check the row numbers against the [sales](benchmarks_general/v1/tasks/task_g17/acceptance/sales.csv) and [returns](benchmarks_general/v1/tasks/task_g17/acceptance/returns.csv). The totals can balance even when a return is matched to the wrong sale. This prompt covers one part of G17. The task file lists the full requirements.

</details>

<details>
<summary><strong>Coding</strong> · From a change request to an approved patch</summary>

The screenshot on the right uses a sample Python project. Choose **Auto** (自动协作) and adapt the paths to your repository.

> Read sample/simple.py and rewrite the function's docstring in concise Chinese. Preserve its behavior, run tests/test_simple.py, and briefly summarize the change and test result.

1. Approve directory access when prompted. The activity log shows which source and test files the assistant read.
2. In the working copy, the assistant changed the docstring for `add_one` and kept `return number + 1` intact.
3. Approve the pytest run separately. Here the process exited with code 0 and reported `1 passed`. That result covers only the selected test.
4. Choose **Review changes** (查看修改) to inspect the diff. Apply the draft, discard it, or ask for another revision in the same conversation.

</details>

<details>
<summary><strong>Background runs</strong> · Close the tab and come back to approvals, progress, and patches</summary>

![A book club conversation on the left and a separate coding run with usage and a patch awaiting approval on the right](docs/assets/chat-tasks.png)

The two activities in the screenshot are independent. Write a self-contained task description, select **Run in background** (转到后台…), and check the repository, model, and budget before starting. **Only the current input goes into the task description.** Earlier messages, attachments, and unapplied drafts stay in the conversation.

Keep the local service running and you can close the browser tab. Reopen **Background tasks** (后台任务) to handle approvals or download a patch. After a service interruption, eligible runs can resume from a checkpoint. If you need to sign in again, run `teloop managed pair` in the same directory to get a one-time pairing code.

</details>

## Quick start

You'll need [Python 3.11+](pyproject.toml), Git, and an API key for a model provider. Run these commands in PowerShell. If you already have the repository, run just the last two lines from its root.

```powershell
git clone https://github.com/Wrestle7/teloop.git
cd teloop
python -m pip install -e ".[service]"
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

Set `DEEPSEEK_API_KEY` in `.env`. The [configuration template](.env.example) uses `deepseek-flash` and also includes settings for Qwen, Doubao, and SiliconFlow. Save the file and start the web app.

```powershell
teloop web
```

Your browser opens the [local chat page](http://127.0.0.1:8000). Keep the terminal open and press `Ctrl+C` to stop the service. On Windows, double-clicking [teloop-web.cmd](teloop-web.cmd) opens the same page.

> **Where does my data go?** The web service listens only on the loopback interface. When you use a cloud model, the provider receives your messages, attachments, relevant file contents you authorize the assistant to read, and tool output. Keep secrets out of conversations and never commit `.env`.

<details>
<summary>View the home screen or choose a different project</summary>

![The chat home screen offers starting points for brainstorming, drafting, and reading a project](docs/assets/chat-home.png)

The default workspace is the directory where you start the service. To switch projects, stop the service and run `teloop web --workspace ../my-project` from the directory containing your configured `.env`. Chatting and reading files work without Docker.

</details>

<details>
<summary>Use the terminal, search history, and manage access</summary>

Press `Ctrl+K` in the browser to search conversation titles. In the terminal, use `teloop` to start a conversation, `teloop -c` to continue the latest one in the current directory, or `teloop -r` to choose from history.

![Searching for the Chinese term for book club returns two conversations from the current directory](docs/assets/chat-history.png)

| Action | Web interface | Terminal |
| --- | --- | --- |
| Chat or attach text | 仅聊天 and the attachment button | `/chat`, `/file path` |
| Inspect a project | 只读项目 | `/read` |
| Draft changes and request tests | 自动协作 | `/auto` |
| Review, apply, or discard a draft | 查看修改, 确认写回, 放弃草稿 | `/diff`, `/apply`, `/discard` |
| Find a conversation | 历史对话 | `/sessions` lists conversations, `/history` shows the current one |
| Revoke directory access | 工作目录 menu | `/revoke` |

By default, teloop stores messages, attachment contents, and drafts in plain text in `~/.teloop/chat.sqlite3`. Set `TELOOP_HOME` to change the storage directory. Directory access is scoped to the conversation in the current process. After a restart, teloop asks again before accessing the project.

</details>

<details>
<summary>Build the Docker image before running pytest from chat</summary>

Start Docker and build the [test image](Dockerfile.sandbox) from the teloop repository root. Applying a draft also requires Git.

```powershell
Get-Content -Raw -Encoding UTF8 Dockerfile.sandbox | docker build -t agent-harness-sandbox:py311 -
```

Project tools in chat can list directories, read and search files, create or edit text files, and run pytest. Each pytest run needs separate approval. The chat tools cannot run arbitrary shell commands, delete or rename files, switch branches, or resolve Git conflicts automatically.

</details>

## Capability ledger

Each capability is marked as implemented, partially implemented, or planned. Follow a capability name to its source code and the links in the description to its tests. With the web service running, open a second terminal in the same directory and run [`teloop managed capabilities`](src/agent_harness/server/v2.py#L132) to inspect the local service's models, repositories, budget limits, and collaboration options.

| Capability | Status | Description |
|------|------|------|
| [Multi-turn chat](src/agent_harness/conversation.py#L123) | ✅ Implemented | The browser and terminal share history by workspace. You can [resume a conversation](tests/test_chat.py#L88) after reopening it. |
| [Text attachments](src/agent_harness/terminal.py#L73) | ✅ Implemented | Use `/file` to attach text to the next message. The terminal checks [path and size limits](tests/test_chat.py#L73). |
| [Read-only analysis](src/agent_harness/project_chat.py#L185) | ✅ Implemented | Authorize listing, searching, and reading files. This mode [blocks edits and test runs](tests/test_project_chat.py#L44). |
| [Drafts](src/agent_harness/project_chat.py#L60) | ✅ Implemented | Create or edit text in a copy, then [continue editing the draft](tests/test_project_chat.py#L78) when you resume the conversation. |
| [Conflict checks](src/agent_harness/project_chat.py#L83) | ✅ Implemented | Before applying a draft, teloop checks its version and the workspace baseline to [protect your edits](tests/test_project_chat.py#L101). |
| [Docker sandbox](src/agent_harness/sandbox/docker.py#L189) | ✅ Implemented | Build the image first. Each pytest run in chat needs approval and runs with [networking disabled and resource limits](tests/test_docker_sandbox.py#L26). |
| [Execution budgets](src/agent_harness/runtime/budget.py#L99) | ✅ Implemented | Steps and model requests are counted separately. [Retries count toward the request limit](tests/test_budget_ledger.py#L128). |
| [Background runs](src/agent_harness/server/v2.py#L220) | ✅ Implemented | Close the tab while the service keeps running. Reconnect to [catch up on missed events](tests/test_v2_api.py#L249). |
| [Plan updates](src/agent_harness/plan/state.py#L118) | ✅ Implemented | Standalone and background runs can [revise a plan and track changes](tests/test_plan_and_memory.py#L66). At most one item can be in progress. |
| [Read-only MCP](src/agent_harness/runtime/executor.py#L363) | ✅ Implemented | Standalone and background runs can opt into the built-in bridge for [searching and reading files](tests/test_mcp_bridge.py#L135). |
| [General task grading](scripts/general_bench.py#L250) | 🔧 Partially implemented | Development tasks check data, structure, and [whether citations support claims](tests/test_general_bench.py#L78). People still assess reasoning and readability. |
| [Run recovery](src/agent_harness/server/service.py#L285) | 🔧 Partially implemented | Eligible background runs can [resume from a checkpoint](tests/test_managed_service.py#L307). Unconfirmed operations may repeat. |
| [Agent collaboration](src/agent_harness/loop/explorer.py#L204) | 🔧 Partially implemented | Two read-only investigations and a [diff review](src/agent_harness/loop/review.py#L138) are available with fixed roles and [verification requirements](tests/test_collaboration_evidence.py#L189). |
| Dynamic DAG scheduling and replanning | 📋 Planned | Schedule work by dependency and reschedule only affected steps after a failure. This is still a design proposal. |

## Architecture

teloop implements its execution loop in Python with asyncio. **Chat-only mode calls the model directly.** For project work, chat turns and background runs set up their own permissions, tools, and budgets before using the same `AgentLoop` implementation. Solid arrows show calls. Dashed arrows show where state is saved or restored.

```mermaid
flowchart TB
    subgraph UI["01　Interfaces"]
        T["Web and terminal chat"]
        B["Task panel and CLI"]
    end
    subgraph SERVICE["02　Chat and tasks"]
        C["Conversations"]
        M["ManagedRunService"]
    end
    subgraph RUN["03　Execution"]
        P["ProjectTurn · Draft access"]
        R["open_run · Setup"]
        A["AgentLoop · Tool calls"]
    end
    subgraph IO["04　Model + tools"]
        L["Model API"]
        F["File tools and isolated pytest"]
    end
    subgraph STATE["05　Storage"]
        H[("Chats and drafts")]
        D[("Runs and checkpoints")]
    end
    T --> C
    B --> M
    C -->|Chat only| L
    C -->|Project work| P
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

**Why keep chat and run state separate?** A conversation needs the messages and any unapplied draft. A background run also needs to track approvals, remaining budget, and the last event the client received. One FastAPI service hosts both views, with separate storage for each.

- **Follow a message** from the [browser](src/agent_harness/server/chat.py#L116) or [terminal](src/agent_harness/terminal.py#L151) through [mode selection](src/agent_harness/conversation.py#L206) to [project execution](src/agent_harness/project_chat.py#L280).
- **Follow a background run** from the [task service](src/agent_harness/server/service.py#L385) through [runtime setup](src/agent_harness/runtime/executor.py#L318) to the [execution loop](src/agent_harness/loop/engine.py#L317). Web chat streams messages and tool progress as newline-delimited JSON. Background runs publish [server-sent events](src/agent_harness/server/v2.py#L220).

## Benchmarks

The two historical studies below used different tasks, models, and request limits. Their scores cannot be compared directly. **Passing both** means the submitted work passed the public and hidden checks. A run can exhaust its budget and still leave a correct submission, so the development set also reports how many runs finished normally and passed both checks.

### Chinese development set · 30 tasks

[Development set v1](benchmarks_general/v1/README.md) contains 24 general tasks and 6 coding tasks that span multiple files. General tasks require verifiable tables, documents, or structured outputs. We ran each task once on revision `01f7b34` with `deepseek-flash` at temperature 0. Each run allowed up to 20 steps and 10 model requests, with a limit of 1,536 output tokens per response.

| Task type | Passed public | Passed both | Finished normally and passed both | Model requests | Total tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| General | 9/24 | 3/24 (12.5%) | 2/24 | 221 | 1,144,776 |
| Coding | 5/6 | 1/6 (16.7%) | 1/6 | 48 | 243,701 |

G02, G04, and G07 passed both checks in the general set. C04 was the only coding task to do so. Of the 14 submissions that passed public checks, 10 failed the hidden checks. A separate [grader test](tests/test_general_bench.py#L78) illustrates why this matters. Swapping two genuine quotations preserves the file format, but the hidden check catches that each quotation now supports the wrong claim.

Ten runs finished normally, 14 reached the request limit, and 6 triggered the repeated-action guard. G07 used its entire request budget and still passed both checks.

These figures come from local per-task evaluation records. The raw run logs are unpublished. The repository includes the [tasks and run commands](benchmarks_general/v1/README.md) and [grader verification instructions](benchmarks_general/v1/verification.md). This study used only the development set and excluded [holdout sets A and B](benchmarks_general/README.md).

### Open-source repository repairs · 20 tasks

The [20 repair tasks](benchmarks_real/SOURCES.md) come from real issues and pull requests in more-itertools, Click, and packaging. We wrote the prompts and evaluation tests for this study. All three clients used `deepseek-chat` at temperature 0, a limit of 25 model requests per task, the same five repository tools, and the same Docker evaluation environment.

| Client | Passed both | Model requests | Total tokens | Self-test calls | Passed self-test after last edit but failed evaluation |
| --- | ---: | ---: | ---: | ---: | ---: |
| teloop | 13/20 | 311 | 4,861,123 | 74 | 4 tasks |
| Kimi Code CLI 2.10.0 | 14/20 | 276 | 7,330,565 | 34 | 3 tasks |
| OpenCode 1.18.32 | 13/20 | 299 | 5,093,642 | 33 | 2 tasks |

teloop made 74 self-test calls. On four tasks the tests it chose after the final edit passed, yet independent evaluation failed. **Before accepting a change, check which requirements the selected tests cover.** Standardizing tools and budgets changes how the clients behave. The results describe this small study under these specific conditions.

[Per-task results and totals](benchmarks_real/results/20261215/support.json) · [Design trade-offs](docs/design_decisions.md) · [When to stop a run](benchmarks_real/results/20261215/REPORT.md)

## Development and verification

Install the development dependencies, check chat, drafts, and web assets, then verify the 20-task client statistics offline. These commands make no model calls by default.

```powershell
python -m pip install -e ".[dev,service]"
python -m pytest -q tests/test_chat.py tests/test_project_chat.py tests/test_console_assets.py
python -m scripts.decision_report
```

Run the full suite with `python -m pytest -p no:cacheprovider -ra tests`. Docker tests need a working Docker environment. Live model evaluations use API credits, so check your budget first.

[User guide](docs/agent_workflow.md) · [Engineering decisions](docs/decisions/README.md) · [Failure analysis](docs/notes/failures.md) · [Repository experiments](benchmarks_real/EXPERIMENTS.md) · [CI](https://github.com/Wrestle7/teloop/actions/workflows/ci.yml)

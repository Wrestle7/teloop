"""命令行入口（CLI）。

当前提供：
- 默认启动本机对话；web 打开共享同一历史记录的网页。
- `doctor`: 校验实际模型、费用、沙盒、预算和只读工具能力。
- `serve` 和 `managed`: 启动同机服务并在独立客户端中管理任务。
- `run`: 支持选择 API（--provider 或交互式选择）并在执行前二次确认。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import subprocess
import sys
from collections.abc import Callable
from importlib.util import find_spec
from pathlib import Path

from agent_harness import __version__
from agent_harness.capabilities import capabilities
from agent_harness.config import AgentConfig, LLMProvider, SandboxMode, public_model_id
from agent_harness.managed_args import add_managed, add_model_flags, model_id, read_closeout
from agent_harness.evals import TrialResult, load_benchmark_tasks, render_markdown_report, run_eval_suite
from agent_harness.loop.checkpoint import load_snapshot
from agent_harness.runtime import RunSpec, open_run, validated_config
from agent_harness.runtime.delivery import check_output_paths, recover_delivery, recover_legacy_delivery
from agent_harness.runtime.spec import COLLABORATION_FIELDS
from agent_harness.sandbox import SandboxInitError, check_docker_available
from agent_harness.sandbox.patch import reconcile_patch
from agent_harness.schemas import BudgetState, LimitReason, RunSummary, StopReason, TraceEvent
from agent_harness.trace import TraceEventCallback
from agent_harness.tools.mcp_catalog import MCPServer, load_mcp_config, mcp_capabilities, resolve_mcp_servers


def _format_key_status(configured: bool) -> str:
    return "configured (masked)" if configured else "NOT configured"


def select_and_confirm_provider(
    config: AgentConfig,
    requested_provider: str | None = None,
    auto_confirm: bool = False,
    input_fn: Callable[[str], str] = input,
    requested_model: str | None = None,
) -> AgentConfig | None:
    """选择要使用的 LLM API 并在启动前进行确认。

    返回切换后的 AgentConfig；若用户取消则返回 None。
    """
    providers = [p for p in LLMProvider if p in config.profiles]

    if requested_provider is not None:
        chosen_cfg = config.with_provider(requested_provider)
    elif auto_confirm:
        chosen_cfg = config
    else:
        print("请选择要运行的 LLM API：")
        for idx, prov in enumerate(providers, start=1):
            prof = config.profiles[prov]
            default_mark = " [默认]" if prov == config.provider else ""
            print(
                f"  [{idx}] {prov.value:<8} | model={public_model_id(prof.model) or '未公开'} | "
                f"key={_format_key_status(prof.has_api_key)}{default_mark}"
            )
        raw_choice = input_fn(f"请输入编号 (1-{len(providers)}) 或名称 [回车默认 {config.provider.value}]: ").strip().lower()
        if raw_choice == "ds":
            raw_choice = "deepseek"
        if not raw_choice:
            chosen_cfg = config
        elif raw_choice in {str(i) for i in range(1, len(providers) + 1)}:
            chosen_cfg = config.with_provider(providers[int(raw_choice) - 1])
        elif raw_choice in providers:
            chosen_cfg = config.with_provider(raw_choice)
        else:
            print(f"无效选择: {raw_choice!r}，已取消运行。")
            return None

    chosen_cfg = chosen_cfg.with_model(requested_model)
    active = chosen_cfg.active_profile
    print(
        f"\n即将使用 API -> provider={active.provider.value} | "
        f"model={public_model_id(active.model) or '未公开'} | pricing={chosen_cfg.pricing_mode} | "
        f"key={_format_key_status(active.has_api_key)}"
    )
    if chosen_cfg.pricing_mode == "unknown":
        print("当前模型缺少可靠单价，实际费用未知。主请求会预留剩余额度。")

    if auto_confirm:
        return chosen_cfg

    confirm = input_fn("确认使用该 API 继续运行？[Y/n]: ").strip().lower()
    if confirm in {"", "y", "yes"}:
        return chosen_cfg

    print("已取消运行。")
    return None


def cmd_doctor(env_file: str | None, provider: str | None, *, model: str | None = None,
               mcp_config: Path | None = None, probe_mcp: bool = False, json_output: bool = False) -> int:
    """运行本地环境与 API 配置自检。"""
    config = AgentConfig.from_env(env_file=env_file, provider=provider).with_model(model)
    trace_dir = Path(config.trace_dir)
    docker_status = check_docker_available(config.docker_image, timeout_sec=2.0)
    info = capabilities(config, docker_ready=docker_status.ready)
    info["mcp_servers"] = asyncio.run(mcp_capabilities(load_mcp_config(mcp_config), probe=probe_mcp))
    if json_output:
        print(json.dumps(info, ensure_ascii=False, allow_nan=False))
        return 0

    print(f"teloop v{__version__}")
    print(f"Python:        {platform.python_version()} ({sys.executable})")
    print(f"Active API:    {config.provider.value} ({public_model_id(config.model) or '未公开'})")
    print("Available APIs:")
    for item in info["providers"]:
        marker = "*" if item["provider"] == config.provider else " "
        print(
            f"  {marker} {item['provider']:<8} | model={item['model']} | source={item['model_source']} | "
            f"key={_format_key_status(item['configured'])} | pricing={item['pricing_mode']} "
            f"({item['price_source']}) | sandbox={item['sandbox_required'] or 'local/docker'} | "
            f"status={item['reason'] or 'ready'}"
        )
    for server in info["mcp_servers"]:
        print(f"MCP {server['id']} | probed={server['probed']} | available={server['available']} "
              f"| tools={','.join(server['tools'])} | reason={server['reason'] or '-'}")
    print(
        f"Guardrails:    max_steps={config.max_steps}, "
        f"max_cost=${config.max_cost_usd:.2f}, "
        f"timeout={config.tool_timeout_sec:.0f}s, "
        f"retries={config.max_validation_retries}, "
        f"loop_repeat={config.loop_repeat_threshold}"
    )
    print(f"Sandbox:       default={config.sandbox_mode.value} | docker={docker_status.detail}")
    print(f"Trace Dir:     {trace_dir.resolve()}")
    print("Status:        OK")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="teloop",
        description="Native Python Coding Agent Harness (teloop)",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to .env file (default: .env)",
    )
    parser.add_argument(
        "--provider",
        choices=[p.value for p in LLMProvider],
        default=None,
        help="选择模型服务",
    )
    subparsers = parser.add_subparsers(dest="command")
    parser.add_argument("--model", type=model_id, help="覆盖选中提供方的模型 ID")
    parser.add_argument("-c", "--continue", dest="latest", action="store_true", help="继续最近的对话")
    parser.add_argument("-r", dest="pick", action="store_true", help="选择历史对话")
    parser.add_argument("-p", dest="once", metavar="TEXT", help="只回答一次")
    chat = subparsers.add_parser("chat", help="在当前目录连续对话")
    add_model_flags(chat)
    chat.add_argument("--workspace", type=Path, default=Path.cwd())
    chat.add_argument("prompt", nargs="?")
    chat.add_argument("-c", "--continue", dest="latest", action="store_true", default=argparse.SUPPRESS)
    chat.add_argument("-r", dest="pick", action="store_true", default=argparse.SUPPRESS)

    add_managed(subparsers)
    doctor = subparsers.add_parser("doctor", help="Check Python environment, APIs, and guardrails")
    doctor.add_argument("--json", dest="json_output", action="store_true", help="仅输出可共享的能力 JSON")
    doctor.add_argument("--probe-mcp", action="store_true", help="实际探测内置和登记的 MCP 服务")
    apply_parser = subparsers.add_parser("apply-patch", help="验证交付补丁和文件基线，显式 --write 才应用")
    apply_parser.add_argument("--repo", type=Path, required=True)
    apply_parser.add_argument("--patch", type=Path, required=True)
    apply_mode = apply_parser.add_mutually_exclusive_group()
    apply_mode.add_argument("--write", action="store_true")
    apply_mode.add_argument("--status", action="store_true", help="只核对写前、写后、混合或漂移状态")
    export = subparsers.add_parser("export-patch", help="从已结束的本地检查点补交付，不发模型请求")
    export.add_argument("--checkpoint", required=True, type=Path)
    export.add_argument("--out-patch", type=Path, help="可选的兼容输出路径，已有不同文件不会被覆盖")
    export.add_argument("--show-diff", action="store_true")
    export.add_argument("--repo", type=Path, help="仅 V1 需要提供仍完全匹配的原仓库")
    export.add_argument("--mode", choices=["dev", "eval"], default="eval", help="V1 原始任务模式")

    run_parser = subparsers.add_parser("run", help="Run Coding Agent on a target repository")
    run_parser.add_argument("--repo", help="目标仓库。仅从已结束 V2 补交付时可省略")
    run_parser.add_argument("--task", help="任务描述。续跑时可省略")
    checkpoint_group = run_parser.add_mutually_exclusive_group()
    checkpoint_group.add_argument("--checkpoint", type=Path, help="保存新的可恢复检查点")
    checkpoint_group.add_argument("--resume", type=Path, help="从上次中断的检查点继续，沿用已花费预算")
    run_parser.add_argument("--retry-request", metavar="REQUEST_ID", action="append",
                            help="续跑时明确批准重试结果未知的指定请求，多条需逐个指定")
    run_parser.add_argument("--max-steps", type=int, choices=range(1, 201), metavar="N")
    run_parser.add_argument("--out-patch", type=Path, help="导出本次编辑和新建文件的净修改，不覆盖已有文件")
    run_parser.add_argument("--mode", choices=["dev", "eval"], default="eval",
                            help="开发模式允许新建文件、补测试和 Docker 受控命令，默认保护测试")
    run_parser.add_argument("--allow-commands", action="store_true", help="允许开发模式自动执行预设的 Docker 检查")
    run_parser.add_argument("--show-diff", action="store_true", help="打印最终交付的 Git diff")
    run_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive API selection/confirmation (for scripts & evals)",
    )
    run_parser.add_argument(
        "--auto-approve-pytest",
        action="store_true",
        help="Allow run_pytest without interactive high-risk confirmation (for evals)",
    )
    run_parser.add_argument(
        "--no-masking",
        action="store_true",
        help="Disable historical observation masking (for A/B ablation experiments)",
    )
    run_parser.add_argument(
        "--use-mcp",
        action="store_true",
        help="Serve read_file and grep via stdio MCP Server instead of in-process built-ins",
    )
    run_parser.add_argument(
        "--no-plan",
        action="store_true",
        help="Disable update_plan tool during this run",
    )
    run_parser.add_argument(
        "--no-memory",
        action="store_true",
        help="Disable project rules and historical failure memory loading",
    )
    run_parser.add_argument(
        "--memory-file",
        default=None,
        help="Optional path to historical failure memory JSONL file",
    )
    run_parser.add_argument(
        "--sandbox",
        choices=[m.value for m in SandboxMode],
        default=None,
        help="Sandbox execution backend: local (default) or docker",
    )

    eval_parser = subparsers.add_parser(
        "eval", help="Run automated benchmark suite (with optional A/B observation masking)"
    )
    eval_parser.add_argument("--memory-file", type=Path, help="指定本轮评测使用的复核经验 JSONL")
    eval_parser.add_argument("--no-memory", action="store_true", help="关闭本轮评测的项目规则和经验加载")
    eval_parser.add_argument(
        "--task-id", action="append", help="Only run the selected task ID (repeatable)",
    )
    eval_parser.add_argument(
        "--benchmarks",
        default="benchmarks",
        help="Path to benchmarks directory (default: benchmarks)",
    )
    eval_parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="Number of repeated runs per task (default: 3)",
    )
    eval_parser.add_argument(
        "--ab",
        action="store_true",
        help="Run A/B comparison (masking_off vs masking_on) on the same benchmark suite",
    )
    eval_parser.add_argument(
        "--output-dir",
        default="runs",
        help="Directory to write eval reports and traces (default: runs)",
    )
    eval_parser.add_argument(
        "--use-mcp",
        action="store_true",
        help="Serve read_file and grep via stdio MCP Server during evaluation",
    )
    eval_parser.add_argument(
        "--sandbox",
        choices=[mode.value for mode in SandboxMode],
        help="Run evaluation tests in a local or Docker sandbox",
    )
    eval_parser.add_argument(
        "--difficulty",
        choices=["easy", "medium", "hard"],
        default=None,
        help="Optional difficulty filter (easy / medium / hard)",
    )
    eval_parser.add_argument(
        "--max-steps",
        type=int,
        default=None,
        help="Optional max_steps override for longer multi-file benchmark tasks",
    )
    eval_parser.add_argument(
        "--keep-recent-tools",
        type=int,
        default=None,
        help="Override keep_recent_tool_messages for observation masking experiments",
    )
    eval_parser.add_argument(
        "--working-set-files",
        type=int,
        default=None,
        help="Protect latest fresh read_file outputs for up to N unique files (working-set-aware masking)",
    )
    eval_parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Number of concurrent evaluation workers via asyncio.Semaphore (default: 4)",
    )
    eval_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive API selection/confirmation",
    )

    serve_parser = subparsers.add_parser("web", aliases=["serve"], help="打开本机对话，按需管理后台任务")
    serve_parser.set_defaults(command="web")
    serve_parser.add_argument("--workspace", type=Path, help="对话工作目录，默认使用当前目录")
    serve_parser.add_argument("--no-open", action="store_true", help="仅打印本机登录链接")
    for mode in (doctor, run_parser, eval_parser, serve_parser):
        add_model_flags(mode)
    for mode in (doctor, run_parser, serve_parser):
        mode.add_argument("--mcp-config", type=Path, help="管理员登记的只读 MCP JSON 文件")
    run_parser.add_argument("--mcp-server", dest="mcp_servers", action="append", help="选择登记的服务 ID，可重复")
    serve_parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    serve_parser.add_argument("--repo", action="append", metavar="ALIAS=PATH", help="登记托管仓库，可重复")
    serve_parser.add_argument("--allow-model", action="append", metavar="PROVIDER=MODEL", help="登记额外可选模型 ID")
    serve_parser.add_argument("--credential-path", type=Path, help="服务私有凭据，默认在数据库同目录的 .private 下")
    serve_parser.add_argument("--managed-root", type=Path, help="托管快照、执行日志及产物根目录")
    serve_parser.add_argument("--approval-timeout", type=float, default=300)
    serve_parser.add_argument("--pairing-ttl", type=float, default=120)
    serve_parser.add_argument("--session-ttl", type=float, default=43200)
    serve_parser.add_argument("--preview-ttl", type=float, default=120)
    serve_parser.add_argument("--sandbox", choices=["local", "docker"])
    serve_parser.add_argument("--max-steps", type=int)
    serve_parser.add_argument("--max-requests", type=int)
    serve_parser.add_argument("--max-cost-usd", type=float)
    serve_parser.add_argument("--max-output-tokens", type=int)
    run_parser.add_argument("--requirements", type=Path, help="读取公开需求 JSON 数组并开启覆盖检查")
    for entry in (run_parser, eval_parser):
        entry.add_argument("--no-lessons", action="store_true", help="仅禁用历史经验，仍保留项目规则")
        entry.add_argument("--max-output-tokens", type=int, metavar="N", help="单次模型响应的 Token 上限")
        entry.add_argument("--max-requests", type=int, choices=range(1, 10001), metavar="N",
                           help="根任务物理请求总上限，含重试和助手")
        entry.add_argument("--completion-hint", action="store_true", help="编辑后自测通过时核验并提示收尾")
        entry.add_argument("--coverage", action="store_true", help="核对需求，评测时优先使用 task.json 的 requirements")
        entry.add_argument("--early-coverage", action="store_true", help="开启需求覆盖，并在首次编辑轮后先检查一次")
        entry.add_argument("--tail-budget", choices=["off", "fixed", "adaptive"], default="off",
                           help="按剩余步数或按费用、状态和步数提示收尾，保留最后一步编辑权")
        entry.add_argument("--retrieval", choices=["off", "map", "references", "hybrid", "graph"])
        entry.add_argument("--edit-feedback", choices=["minimal", "preview", "snapshot"])
        entry.add_argument("--read-window-chars", type=int, metavar="N",
                           help="在 0 到 200000 字符内扩展受保护的最近文件数，0 关闭")
        entry.add_argument("--retain-observation-chars", type=int, metavar="N",
                           help="额外保留互补代码片段及近期观察，按总字符量计，0 关闭")
        entry.add_argument("--no-progress-reminder", action="store_true")
        entry.add_argument("--explore", action="store_true", help="从总预算分配最多 4 步给隔离的只读探索助手")
        entry.add_argument("--explore-evidence", action="store_true", help="启用只读探索，交接时只接受工具核实的行号")
        entry.add_argument("--explore-team", action="store_true", help="双路只读探索，各至多 2 步，总预算不足 10 步时跳过")
        entry.add_argument("--review-diff", action="store_true", help="自测和独立公开检查通过后，最多复核一次当前净差异")
        entry.add_argument("--retrieval-packages-only", action="store_true", help="将仓库检索限定到实现包与根构建配置")
        entry.add_argument("--skills", action="store_true", help="发现仓库内的项目技能，按需只读加载正文")
        entry.add_argument("--match-skills", action="store_true", help="仅展示名称或标签命中任务的最多三项项目技能")
        entry.add_argument("--memory-tag-pairs", action="store_true", help="题面命中两个独立标签时补充召回复核经验")
    serve_parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    serve_parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    serve_parser.add_argument(
        "--allowed-root",
        action="append",
        default=None,
        help="Allowed repository root directory (repeatable; default: benchmarks)",
    )
    serve_parser.add_argument(
        "--db-path",
        default="runs/server_runs.db",
        help="SQLite database path for run history (default: runs/server_runs.db)",
    )
    serve_parser.add_argument(
        "--max-concurrency",
        type=int,
        default=4,
        help="Maximum concurrent Agent runs (default: 4)",
    )
    return parser


def _summarize_tool_args(arguments_raw: str) -> str:
    """提取工具最核心的参数摘要（如 path/pattern/target），用于 CLI 简洁回显。"""
    try:
        parsed = json.loads(arguments_raw)
    except json.JSONDecodeError:
        return arguments_raw[:40]
    if not isinstance(parsed, dict) or not parsed:
        return ""
    for key in ("path", "target", "pattern"):
        if key in parsed and parsed[key] not in (None, ""):
            val = str(parsed[key])
            return val if len(val) <= 48 else (val[:45] + "...")
    first_k, first_v = next(iter(parsed.items()))
    summary = f"{first_k}={first_v}"
    return summary if len(summary) <= 48 else (summary[:45] + "...")


def make_cli_event_printer(
    print_fn: Callable[[str], None] | None = None,
) -> TraceEventCallback:
    """构造面向 CLI `run` 的轻量实时步骤回显回调（评测模式不挂载，保持静默）。"""
    emit = print_fn or (lambda line: print(line, flush=True))
    arg_summaries: dict[str, str] = {}

    def _on_event(event: TraceEvent) -> None:
        step = event.step
        p = event.payload
        etype = event.event_type

        if etype == "request_settled" and p.get("model_mismatch") is True:
            emit(f"[Step {step}] 服务返回的模型 ID 与请求不一致，费用仍按已冻结的请求配置估算。")
            return

        if etype == "tool_call":
            tc_id = str(p.get("id", ""))
            if tc_id:
                arg_summaries[tc_id] = _summarize_tool_args(str(p.get("arguments_raw", "")))
            return

        if etype == "tool_result":
            tc_id = str(p.get("tool_call_id", ""))
            name = str(p.get("name", "tool"))
            arg_hint = arg_summaries.get(tc_id, "")
            ok = bool(p.get("ok", False))
            duration_ms = float(p.get("duration_ms", 0.0))
            status = "ok" if ok else f"FAIL [{p.get('error_type') or 'error'}]"
            emit(f"[Step {step}] tool: {name}({arg_hint}) -> {status} ({duration_ms:.0f}ms)")
            return

        if etype == "context_masked":
            cnt = int(p.get("masked_count", 0))
            saved = int(p.get("chars_saved", 0))
            noun = "message" if cnt == 1 else "messages"
            emit(f"[Step {step}] context: masked {cnt} old tool {noun} (-{saved:,} chars)")
            return

        if etype == "context_truncated":
            name = str(p.get("name", "tool"))
            orig = int(p.get("original_chars", 0))
            final = int(p.get("final_chars", 0))
            emit(f"[Step {step}] context: truncated {name} output ({orig:,} -> {final:,} chars)")
            return

        if etype == "llm_retry":
            attempt = p.get("attempt")
            max_retries = p.get("max_retries")
            delay = p.get("delay_sec")
            err = p.get("error_type", "error")
            emit(f"[Step {step}] llm: retry {attempt}/{max_retries} in {delay}s ({err})")
            return

        if etype == "verifier_check":
            passed = bool(p.get("passed", False))
            reason = str(p.get("reason", ""))
            if passed:
                emit(f"[Step {step}] verifier: pytest -> PASSED (hash verified)")
            else:
                emit(f"[Step {step}] verifier: pytest -> FAILED [{reason}]")
            return

        if etype == "guardrail_triggered":
            reason = str(p.get("reason", "unknown"))
            emit(f"[Step {step}] guardrail: triggered [{reason}]")
            return

        if etype == "memory_loaded":
            rules_src = p.get("rules_source") or "none"
            lessons = p.get("lesson_ids") or []
            conflicts = p.get("conflict_groups") or []
            emit(
                f"[Step {step}] memory: rules={rules_src}, "
                f"lessons={len(lessons)}, conflicts={len(conflicts)}"
            )
            return

        if etype == "memory_warning":
            emit(f"[Step {step}] memory warning: {p.get('warning', '')}")
            return

        if etype in {"plan_updated", "plan_replanned"}:
            ver = p.get("version", 0)
            done = p.get("completed_items", 0)
            total = p.get("total_items", 0)
            tag = "replan" if etype == "plan_replanned" else "plan"
            reason = f" ({p.get('replan_reason')})" if p.get("replan_reason") else ""
            emit(f"[Step {step}] {tag}: v{ver} ({done}/{total} done){reason}")
            return

        if etype == "tools_filtered":
            total_t = p.get("total_tools", 0)
            sel_t = p.get("selected_tools", 0)
            saved = int(p.get("schema_chars_saved", 0))
            emit(f"[Step {step}] tools: filtered {total_t} -> {sel_t} (-{saved:,} schema chars)")
            return

        if etype == "redundant_read_detected":
            emit(
                f"[Step {step}] guard: redundant read on {p.get('path')} "
                f"(x{p.get('chunk_read_count')})"
            )

    return _on_event


def build_cli_spec(
    config: AgentConfig,
    repo_path: str | Path,
    task: str,
    *,
    auto_approve_pytest: bool = False,
    use_mcp: bool = False,
    mcp_servers: tuple[MCPServer, ...] = (),
    out_patch: Path | None = None,
    development: bool = False,
    allow_commands: bool = False,
    show_diff: bool = False,
    checkpoint_path: Path | None = None,
    resume: bool = False,
) -> RunSpec:
    return RunSpec.create(
        source="cli", config=config, repo=repo_path, task=task,
        mcp_servers=mcp_servers,
        auto_approve_pytest=auto_approve_pytest, use_mcp=use_mcp, out_patch=out_patch,
        development=development, allow_commands=allow_commands, show_diff=show_diff,
        checkpoint_path=checkpoint_path, resume=resume,
    )


async def _execute_agent_run(
    config: AgentConfig,
    repo_path: str | Path,
    task: str,
    *,
    auto_approve_pytest: bool = False,
    use_mcp: bool = False,
    mcp_servers: tuple[MCPServer, ...] = (),
    on_event: TraceEventCallback | None = None,
    out_patch: Path | None = None,
    development: bool = False,
    allow_commands: bool = False,
    show_diff: bool = False,
    checkpoint_path: Path | None = None,
    resume: bool = False,
    retry_request: str | tuple[str, ...] | list[str] | None = None,
) -> RunSummary:
    """保持单机调用约定，运行资源由共享会话管理。"""
    spec = build_cli_spec(
        config, repo_path, task, auto_approve_pytest=auto_approve_pytest, use_mcp=use_mcp,
        mcp_servers=mcp_servers,
        out_patch=out_patch, development=development, allow_commands=allow_commands,
        show_diff=show_diff, checkpoint_path=checkpoint_path, resume=resume,
    )
    async with open_run(spec, on_event=on_event, retry_request=retry_request) as session:
        outcome = await session.run()
    if outcome.patch_error is not None:
        raise RuntimeError(outcome.patch_error)
    if out_patch is not None or show_diff or development:
        print(f"补丁已保存到 {outcome.patch}" if outcome.patch else "本次没有可导出的净修改")
        if outcome.patch and show_diff:
            print(outcome.patch.read_text(encoding="utf8", errors="replace"))
    if outcome.summary is None:
        raise RuntimeError("执行未产生终态摘要")
    return outcome.summary


def _print_limit(stop: str | None, reason: LimitReason | None) -> None:
    if stop == StopReason.MAX_STEPS:
        reason = LimitReason.STEP_LIMIT
    if reason:
        label = {
            LimitReason.REQUEST_LIMIT: "物理请求次数已达上限",
            LimitReason.COST_LIMIT: "费用已达上限或剩余额度不足以预占下一笔",
            LimitReason.STEP_LIMIT: "逻辑步数已达上限",
            LimitReason.NODE_STEP_LIMIT: "节点步数已达上限",
            LimitReason.INPUT_TOO_LARGE: "单次请求输入超过上界",
            LimitReason.UNKNOWN_INPUT_BOUND: "缺少可信的单次输入上界",
            LimitReason.UNKNOWN_PRICE: "缺少可靠费率",
            LimitReason.MAIN_RESERVE: "需要保留主任务预算",
        }[reason]
        print(f"限额明细 {reason.value}（{label}）")
    elif stop == StopReason.MAX_COST:
        print("预算限制触发，历史记录未保留具体类别")


def _print_budget(budget: BudgetState) -> None:
    partial = budget.unpriced_requests or budget.missing_usage_requests or budget.unknown_requests
    total = (f"总费用未知，已估 USD {budget.total_cost_usd:.8f}" if partial
             else f"估算费用 USD {budget.total_cost_usd:.8f}")
    print(f"累计步数 {budget.steps_used}，Token {budget.total_tokens}，{total}，"
          f"已知物理请求 {budget.physical_requests}，在途预留 USD {budget.reserved_cost_usd:.8f}")
    print(f"本次请求 {budget.delta_requests}，新增 Token {budget.delta_tokens}，"
          f"新增估算费用 USD {budget.delta_cost_usd:.8f}，缺失用量 {budget.missing_usage_requests} 次，"
          f"未定价 {budget.unpriced_requests} 次")
    if not budget.physical_requests_complete:
        print("早期检查点未记录全部物理请求")
    if budget.unknown_request_ids:
        print("待核对请求", *budget.unknown_request_ids)


def _export_finished(args: argparse.Namespace, path: Path, config: AgentConfig | None = None) -> int:
    try:
        saved = load_snapshot(path)
        expected_task = getattr(args, "task", None)
        if saved.version == 1:
            if not args.repo:
                raise ValueError("V1 必须提供 --repo 以核对原始基线和配置")
            if config is None:
                config = AgentConfig.from_env(env_file=args.env_file)
                if args.provider:
                    config = config.with_provider(args.provider)
            state, receipt = asyncio.run(recover_legacy_delivery(
                path, repo=Path(args.repo), config=config, development=args.mode == "dev",
                out_patch=args.out_patch, expected_task=expected_task,
            ))
            print("V1 已复核原始指纹，仅重建候选，验收状态未绑定")
        else:
            state, receipt = recover_delivery(path, out_patch=args.out_patch, expected_task=expected_task)
            print("原公开验收", state.delivery.verification_reason or "未执行")
        print(f"原停止原因 {state.stop}，本次离线补交付未发起模型请求")
        _print_limit(state.stop, state.cursor.limit_reason)
        if receipt is None:
            print("本次没有可导出的净修改")
        else:
            print("交付 ID", receipt.delivery_id)
            print("补丁已保存到", args.out_patch or receipt.patch)
            if args.show_diff:
                print(receipt.patch.read_text(encoding="utf8", errors="replace"))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"补交付失败 {exc}")
        return 1


def _collaboration_options(args: argparse.Namespace, parser: argparse.ArgumentParser) -> dict[str, bool]:
    options = {flag: True for flag in COLLABORATION_FIELDS if getattr(args, flag)}
    if args.explore_evidence:
        options["explore"] = True
    if options.get("explore") and args.explore_team:
        parser.error("--explore-team 与 --explore、--explore-evidence 互斥")
    if options.get("explore") and args.max_steps is not None and args.max_steps < 3:
        parser.error("--explore 至少需要 3 步总预算")
    return options


def _service_app(args: argparse.Namespace):
    from agent_harness.server import create_app

    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("网页服务只允许本机回环地址")
    if not 0 <= args.port <= 65535 or args.max_concurrency < 1:
        raise ValueError("端口或任务容量不合法")
    repos, models = {}, {}
    for entry in args.repo or ():
        alias, sep, root = entry.partition("=")
        if (not sep or not alias or not root or alias in repos or not Path(root).is_dir()
                or Path(root).is_symlink()):
            raise ValueError("仓库登记需使用唯一别名和已有目录，格式为 --repo 别名=路径")
        repos[alias] = Path(root).resolve()
    workspace = (args.workspace or (next(iter(repos.values())) if len(repos) == 1 else Path.cwd())).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("工作目录不存在")
    if not repos:
        repos["当前项目"] = workspace
    for entry in args.allow_model or ():
        provider, sep, model = entry.partition("=")
        if not sep or not provider or not model:
            raise ValueError("--allow-model 格式为 提供方=模型ID")
        models.setdefault(provider, []).append(model)
    cfg = AgentConfig.from_env(env_file=args.env_file, provider=args.provider, sandbox_mode=args.sandbox)
    fields = ("max_steps", "max_requests", "max_cost_usd", "max_output_tokens")
    config = validated_config(cfg.with_model(args.model),
                              {k: getattr(args, k) for k in fields if getattr(args, k) is not None})
    return create_app(
        base_config=config, db_path=args.db_path, max_concurrent_runs=args.max_concurrency,
        allowed_repo_roots=args.allowed_root or tuple(repos.values()),
        registered_repos=repos, allowed_models=models, managed_root=args.managed_root,
        chat_workspace=workspace,
        credential_path=args.credential_path, approval_timeout_sec=args.approval_timeout,
        pairing_ttl_sec=args.pairing_ttl, session_ttl_sec=args.session_ttl, preview_ttl_sec=args.preview_ttl,
        mcp_servers=load_mcp_config(args.mcp_config),
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and not argv[0].startswith("-") and argv[0] not in {
        "chat", "web", "managed", "serve", "eval", "run", "doctor", "apply-patch", "export-patch"
    }:
        if Path(argv[0]).is_dir():
            argv = ["chat", "--workspace", *argv]
        else:
            argv.insert(0, "chat")
    args = parser.parse_args(argv)
    if args.command in {None, "chat"}:
        from agent_harness.terminal import start

        return start(args)

    if args.command in {"web", "managed"}:
        required = ["fastapi", "uvicorn", "aiosqlite", "httpx_sse"]
        if args.command == "web":
            required.append("markdown_it")
        if sys.platform == "win32":
            required.append("win32security")
        missing = [name for name in required if find_spec(name) is None]
        if missing:
            parser.error(f"缺少服务依赖 {', '.join(missing)}，请安装 teloop[service]。")
        if args.command == "managed":
            from agent_harness.managed_client import run_command

            return run_command(args)

    if args.command == "doctor":
        try:
            return cmd_doctor(args.env_file, args.provider, model=args.model, mcp_config=args.mcp_config,
                              probe_mcp=args.probe_mcp, json_output=args.json_output)
        except (OSError, ValueError):
            parser.error("诊断失败，请检查配置、模型 ID、预算和 MCP 登记文件")

    if args.command == "export-patch":
        return _export_finished(args, args.checkpoint)

    if args.command == "apply-patch":
        try:
            review = reconcile_patch(args.repo, args.patch, write=args.write)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"补丁校验或应用失败 {exc}")
            return 1
        if args.status:
            print("写回状态", review.status)
        if review.status in {"mixed", "drift"}:
            print("目标为混合状态" if review.status == "mixed" else "目标基线漂移", "已停止写回")
            print("写前", *review.before, "写后", *review.after, "未知内容", *review.conflicts)
            return 1
        if review.status == "after":
            print("目标已一致，未重复写入", *review.paths)
        else:
            print("已应用" if review.written else "写前状态，预检通过，未写入", *review.paths)
        return 0

    legacy_finished = False
    if args.command == "run":
        checkpoint_path = args.resume or args.checkpoint
        if checkpoint_path is not None:
            try:
                check_output_paths(checkpoint_path, args.out_patch)
            except (OSError, ValueError) as exc:
                print(f"输出路径冲突 {exc}")
                return 1
        if args.retry_request is not None and (
            not args.resume or any(not value.strip() for value in args.retry_request)
            or len(set(args.retry_request)) != len(args.retry_request)
        ):
            parser.error("--retry-request 必须与 --resume 及明确、不重复的请求 ID 一起使用")
        if args.resume:
            try:
                saved = load_snapshot(args.resume)
            except (OSError, ValueError) as exc:
                parser.error(f"无法读取检查点 {exc}")
            if saved.state == "finished":
                if args.retry_request or (args.out_patch is None and not args.show_diff):
                    print("任务已经结束，补交付请使用 export-patch 或指定 --out-patch")
                    return 1
                if saved.version == 2:
                    return _export_finished(args, args.resume)
                legacy_finished = True
            if not args.task:
                args.task = saved.task
        if not args.repo:
            parser.error("请指定 --repo")

    features = {}
    if args.command in ("run", "eval"):
        try:
            features["closeout"] = read_closeout(args)
        except (OSError, ValueError) as exc:
            parser.error(f"需求清单读取失败 {exc}")
        if args.no_lessons:
            features["enable_lessons"] = False
        if (args.no_memory or args.no_lessons) and (args.memory_file or args.memory_tag_pairs):
            parser.error("关闭记忆时不能同时指定经验文件或补充召回")
        if args.memory_file and not Path(args.memory_file).is_file():
            parser.error("指定的经验文件不存在")
        if args.read_window_chars is not None and not 0 <= args.read_window_chars <= 200000:
            parser.error("--read-window-chars 需要 0 到 200000 的整数")
        if args.retain_observation_chars is not None and not 0 <= args.retain_observation_chars <= 500000:
            parser.error("--retain-observation-chars 需要 0 到 500000 的整数")
        features.update(_collaboration_options(args, parser))
        if args.max_output_tokens is not None and args.max_output_tokens < 1:
            parser.error("--max-output-tokens 需要正整数")
        for name in ("retrieval", "edit_feedback", "read_window_chars", "retain_observation_chars",
                     "max_output_tokens", "max_requests"):
            if getattr(args, name) is not None:
                features[name] = getattr(args, name)
        if args.no_progress_reminder:
            features["progress_reminder"] = False
        if args.retrieval_packages_only:
            features["retrieval_packages_only"] = True
        if args.skills or args.match_skills:
            features["skills"] = True
        if args.match_skills:
            features["match_skills"] = True
        if args.memory_tag_pairs:
            features["memory_tag_pairs"] = True

    if args.command == "run":
        if not args.task:
            parser.error("请指定 --task 或 --resume")
        if not legacy_finished and args.out_patch is not None and (
            args.out_patch.exists() or Path(str(args.out_patch) + ".json").exists()
        ):
            print(f"补丁已存在，请换一个输出路径 {args.out_patch}")
            return 1
        config = AgentConfig.from_env(env_file=args.env_file)
        if legacy_finished:
            confirmed = config.with_provider(args.provider) if args.provider else config
            confirmed = confirmed.with_model(args.model)
        else:
            confirmed = select_and_confirm_provider(
                config=config, requested_provider=args.provider, auto_confirm=args.yes,
                requested_model=args.model,
            )
            if confirmed is None:
                return 130
            if not confirmed.has_api_key:
                print(f"错误：所选 provider={confirmed.provider.value} 尚未配置有效 API Key，请先在 .env 中填写。")
                return 1

        overrides: dict[str, object] = dict(features)
        if args.max_steps is not None:
            overrides["max_steps"] = args.max_steps
        if args.no_masking:
            overrides["enable_observation_masking"] = False
        if args.no_plan:
            overrides["enable_plan_tool"] = False
        if args.no_memory:
            overrides["enable_memory"] = False
        if args.memory_file:
            overrides.update(memory_file=Path(args.memory_file), enable_memory=True)
        if args.sandbox:
            overrides["sandbox_mode"] = SandboxMode(args.sandbox)
        try:
            confirmed = validated_config(confirmed, overrides)
        except ValueError as exc:
            parser.error(f"运行参数无效 {exc}")
        if args.allow_commands and not (args.mode == "dev" and args.auto_approve_pytest
                                        and confirmed.sandbox_mode == SandboxMode.DOCKER):
            parser.error("--allow-commands 需同时指定 --mode dev --sandbox docker --auto-approve-pytest")
        if legacy_finished:
            return _export_finished(args, args.resume, config=confirmed)

        if confirmed.sandbox_mode == SandboxMode.DOCKER:
            docker_status = check_docker_available(confirmed.docker_image)
            if not docker_status.ready:
                print(f"错误：Docker 沙盒不可用：{docker_status.detail}")
                return 1

        try:
            selected_mcp = resolve_mcp_servers(load_mcp_config(args.mcp_config), args.mcp_servers)
            summary = asyncio.run(
                _execute_agent_run(
                    config=confirmed,
                    repo_path=args.repo,
                    task=args.task,
                    auto_approve_pytest=args.auto_approve_pytest,
                    use_mcp=args.use_mcp,
                    mcp_servers=selected_mcp,
                    on_event=make_cli_event_printer(),
                    out_patch=args.out_patch,
                    development=args.mode == "dev",
                    allow_commands=args.allow_commands,
                    show_diff=args.show_diff,
                    checkpoint_path=args.resume or args.checkpoint,
                    resume=args.resume is not None,
                    retry_request=tuple(args.retry_request) if args.retry_request else None,
                )
            )
        except SandboxInitError as exc:
            print(f"沙盒初始化失败：{exc}")
            return 1
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
            print(f"任务执行或补丁导出失败 {exc}")
            return 1

        print(f"\n=== Agent Run Summary ({summary.run_id}) ===")
        print(f"Stop Reason: {summary.stop_reason.value}")
        _print_limit(summary.stop_reason, summary.limit_reason)
        _print_budget(summary.budget)
        print(f"Trace File:  {summary.trace_path}")
        if summary.closeout and confirmed.closeout.enabled:
            state = summary.closeout
            print(f"代码版本 {state.revision}，公开终检 {state.final_reason or '未执行'}，"
                  f"交卷 {state.submissions} 次，驳回 {state.rejected} 次，无效回复 {state.invalid_answers} 次")
            verdict = {True: "接纳", False: "未接纳", None: "未交卷"}[state.accepted]
            print(f"综合验收 {verdict}（{state.acceptance_reason or '未执行'}）")
            for key, ev in state.evidence.items():
                print(f"  {key}  {ev.status}  {ev.reason}（第 {ev.step} 步）")
        print(f"Answer:\n{summary.final_answer}")
        return 0 if summary.stop_reason == StopReason.COMPLETED else 1

    if args.command == "eval":
        if args.repeats < 1:
            print("错误：--repeats 必须为 >= 1 的正整数。")
            return 1
        config = AgentConfig.from_env(env_file=args.env_file)
        confirmed = select_and_confirm_provider(
            config=config,
            requested_provider=args.provider,
            requested_model=args.model,
            auto_confirm=args.yes,
        )
        if confirmed is None:
            return 130
        if not confirmed.has_api_key:
            print(f"错误：所选 provider={confirmed.provider.value} 尚未配置有效 API Key，请先在 .env 中填写。")
            return 1

        try:
            tasks = load_benchmark_tasks(args.benchmarks)
        except (FileNotFoundError, ValueError) as exc:
            print(f"加载评测基准失败：{exc}")
            return 1

        if args.task_id:
            unknown = set(args.task_id) - {t.task_id for t in tasks}
            if unknown:
                parser.error(f"未知评测任务 {sorted(unknown)}")
            tasks = [t for t in tasks if t.task_id in args.task_id]
        if args.difficulty:
            tasks = [t for t in tasks if t.difficulty == args.difficulty]
            if not tasks:
                print(f"错误：基准目录中未找到 difficulty={args.difficulty} 的任务。")
                return 1

        eval_overrides: dict[str, object] = dict(features)
        if args.no_memory:
            eval_overrides["enable_memory"] = False
        if args.memory_file:
            eval_overrides.update(memory_file=args.memory_file, enable_memory=True)
        if args.max_steps is not None:
            eval_overrides["max_steps"] = args.max_steps
        if args.keep_recent_tools is not None:
            eval_overrides["keep_recent_tool_messages"] = args.keep_recent_tools
        if args.working_set_files is not None:
            eval_overrides["protect_unique_read_files"] = args.working_set_files
        if args.sandbox is not None:
            eval_overrides["sandbox_mode"] = SandboxMode(args.sandbox)
        try:
            confirmed = validated_config(confirmed, eval_overrides)
        except ValueError as exc:
            parser.error(f"评测参数无效 {exc}")

        if confirmed.sandbox_mode == SandboxMode.DOCKER:
            docker_status = check_docker_available(confirmed.docker_image)
            if not docker_status.ready:
                print(f"错误：Docker 沙盒不可用：{docker_status.detail}")
                return 1

        def _print_progress(trial: TrialResult) -> None:
            status = "PASS" if trial.passed else "FAIL"
            print(
                f"  [{trial.variant}] {trial.task_id} #{trial.trial_index} -> {status} "
                f"(stop={trial.stop_reason}, steps={trial.steps_used}, "
                f"tokens={trial.total_tokens}, {trial.latency_sec:.1f}s)",
                flush=True,
            )

        print(
            f"\n开始自动化评测：{len(tasks)} 条任务 × {args.repeats} 次"
            f"（{'A/B 开/关折叠对照' if args.ab else '单组评测'}，并发={max(1, args.concurrency)}）..."
        )
        report = asyncio.run(
            run_eval_suite(
                config=confirmed,
                tasks=tasks,
                repeats=args.repeats,
                ab_masking=args.ab,
                output_dir=args.output_dir,
                use_mcp=args.use_mcp,
                concurrency=max(1, args.concurrency),
                on_trial_complete=_print_progress,
            )
        )
        print("\n" + render_markdown_report(report))
        print(f"报告已落盘至: {report.output_dir}")
        return 0

    if args.command == "web":
        from agent_harness.server.chat import serve

        try:
            app = _service_app(args)
            return serve(app, args.host, args.port, args.no_open, reopen=argv == ["web"])
        except OSError as exc:
            parser.error(f"无法打开本机服务，请检查端口和目录。{exc}")
        except ValueError as exc:
            parser.error(str(exc) if type(exc) is ValueError else "请检查服务配置、路径和任务上限")

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

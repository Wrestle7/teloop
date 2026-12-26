"""命令行入口（CLI）。

当前提供：
- `doctor`: 校验 Python 版本、双 API Profile 配置状态（DeepSeek / Qwen）与护栏阈值。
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
from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig, LLMProvider, SandboxMode
from agent_harness.evals import TrialResult, load_benchmark_tasks, render_markdown_report, run_eval_suite
from agent_harness.loop import (
    AgentLoop,
    OpenAICompatibleLLMClient,
    PytestCompletionVerifier,
    make_no_test_edit_guard,
)
from agent_harness.memory import ConflictPolicy, LightweightMemoryManager, MemoryBundle
from agent_harness.loop.checkpoint import Checkpoint, load_snapshot
from agent_harness.plan import PlanState, create_plan_tool
from agent_harness.sandbox import SandboxInitError, SandboxWorkspace, check_docker_available
from agent_harness.sandbox.patch import export_patch, inspect_patch
from agent_harness.tools.development import register_development
from agent_harness.schemas import RunSummary, StopReason, TraceEvent
from agent_harness.tools import (
    AutoApprovePolicy,
    InteractivePermissionPolicy,
    PermissionPolicy,
    StdioMCPClient,
    create_builtin_registry,
)
from agent_harness.trace import TraceEventCallback


def _format_key_status(configured: bool) -> str:
    return "configured (masked)" if configured else "NOT configured"


def select_and_confirm_provider(
    config: AgentConfig,
    requested_provider: str | None = None,
    auto_confirm: bool = False,
    input_fn: Callable[[str], str] = input,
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
                f"  [{idx}] {prov.value:<8} | model={prof.model} | "
                f"base_url={prof.base_url} | key={_format_key_status(prof.has_api_key)}{default_mark}"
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

    active = chosen_cfg.active_profile
    print(
        f"\n即将使用 API -> provider={active.provider.value} | "
        f"model={active.model} | base_url={active.base_url} | "
        f"key={_format_key_status(active.has_api_key)}"
    )

    if auto_confirm:
        return chosen_cfg

    confirm = input_fn("确认使用该 API 继续运行？[Y/n]: ").strip().lower()
    if confirm in {"", "y", "yes"}:
        return chosen_cfg

    print("已取消运行。")
    return None


def cmd_doctor(env_file: str | None, provider: str | None) -> int:
    """运行本地环境与 API 配置自检。"""
    config = AgentConfig.from_env(env_file=env_file, provider=provider)
    trace_dir = Path(config.trace_dir)

    print(f"teloop v{__version__}")
    print(f"Python:        {platform.python_version()} ({sys.executable})")
    print(f"Active API:    {config.provider.value} ({config.model})")
    print("Available APIs:")
    for prov in LLMProvider:
        prof = config.profiles[prov]
        marker = "*" if prov == config.provider else " "
        print(
            f"  {marker} {prov.value:<8} | model={prof.model} | "
            f"base_url={prof.base_url} | key={_format_key_status(prof.has_api_key)}"
        )
    print(
        f"Guardrails:    max_steps={config.max_steps}, "
        f"max_cost=${config.max_cost_usd:.2f}, "
        f"timeout={config.tool_timeout_sec:.0f}s, "
        f"retries={config.max_validation_retries}, "
        f"loop_repeat={config.loop_repeat_threshold}"
    )
    docker_status = check_docker_available(config.docker_image, timeout_sec=2.0)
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
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("doctor", help="Check Python environment, APIs, and guardrails")
    apply_parser = subparsers.add_parser("apply-patch", help="验证交付补丁和文件基线，显式 --write 才应用")
    apply_parser.add_argument("--repo", type=Path, required=True)
    apply_parser.add_argument("--patch", type=Path, required=True)
    apply_parser.add_argument("--write", action="store_true")

    run_parser = subparsers.add_parser("run", help="Run Coding Agent on a target repository")
    run_parser.add_argument("--repo", required=True, help="Path to target repository")
    run_parser.add_argument("--task", help="任务描述。续跑时可省略")
    checkpoint_group = run_parser.add_mutually_exclusive_group()
    checkpoint_group.add_argument("--checkpoint", type=Path, help="保存新的可恢复检查点")
    checkpoint_group.add_argument("--resume", type=Path, help="从上次中断的检查点继续，沿用已花费预算")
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

    serve_parser = subparsers.add_parser(
        "serve", help="Start FastAPI + SSE service for streaming Agent runs"
    )
    run_parser.add_argument("--requirements", type=Path, help="读取公开需求 JSON 数组并开启覆盖检查")
    for entry in (run_parser, eval_parser):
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


async def _execute_agent_run(
    config: AgentConfig,
    repo_path: str | Path,
    task: str,
    *,
    auto_approve_pytest: bool = False,
    use_mcp: bool = False,
    on_event: TraceEventCallback | None = None,
    out_patch: Path | None = None,
    development: bool = False,
    allow_commands: bool = False,
    show_diff: bool = False,
    checkpoint_path: Path | None = None,
    resume: bool = False,
) -> RunSummary:
    """在隔离沙盒中运行完整 Agent Loop，自动装配防作弊护栏、Plan、轻量 Memory 与 pytest 验证器。"""
    source_repo_name = Path(repo_path).resolve().name
    with SandboxWorkspace(
        repo_path,
        mode=config.sandbox_mode.value,
        docker_image=config.docker_image,
    ) as sandbox:
        write_guard = None if development else make_no_test_edit_guard(sandbox)
        auto_tools = frozenset({"run_pytest", "run_command"} if allow_commands else {"run_pytest"})
        policy: PermissionPolicy = (
            AutoApprovePolicy(write_guard=write_guard, allowed_high_risk_tools=auto_tools)
            if auto_approve_pytest
            else InteractivePermissionPolicy(write_guard=write_guard)
        )
        verifier = PytestCompletionVerifier(
            sandbox,
            timeout_sec=config.tool_timeout_sec,
            development=development,
        )
        registry = create_builtin_registry(
            sandbox,
            default_timeout_sec=config.tool_timeout_sec,
            edit_feedback=config.edit_feedback,
        )
        if development:
            register_development(registry, sandbox, config.tool_timeout_sec)
        plan_state: PlanState | None = None
        if config.enable_plan_tool:
            plan_state = PlanState()
            registry.register(create_plan_tool(plan_state))

        memory_bundle: MemoryBundle | None = None
        if config.enable_memory:
            mem_mgr = LightweightMemoryManager(
                memory_file=config.memory_file,
                max_rules_chars=config.max_project_rules_chars,
                top_k=config.max_memory_lessons,
                tag_pairs=config.memory_tag_pairs,
                max_lessons_chars=config.max_memory_lessons_chars,
                conflict_policy=ConflictPolicy(config.memory_conflict_policy),
            )
            memory_bundle = mem_mgr.load_for_task(
                repo_root=sandbox.root,
                task=task,
                repo_label=source_repo_name,
            )

        async def run_and_export(loop: AgentLoop) -> RunSummary:
            if checkpoint_path:
                loop.checkpoint = Checkpoint(checkpoint_path, sandbox, resume=resume)
            result = await loop.run(task=task)
            if out_patch is not None or show_diff or development:
                dest = out_patch or config.trace_dir / "patches" / f"{result.run_id}.patch"
                saved = await asyncio.to_thread(export_patch, sandbox.changes, dest)
                print(f"补丁已保存到 {saved}" if saved else "本次没有可导出的净修改")
                if saved and show_diff:
                    print(saved.read_text(encoding="utf8", errors="replace"))
            return result

        async with OpenAICompatibleLLMClient(config) as llm:
            if use_mcp:
                async with StdioMCPClient.for_readonly_sandbox(
                    sandbox.root,
                    call_timeout_sec=config.tool_timeout_sec,
                ) as mcp_client:
                    await mcp_client.register_into(registry, replace=True)
                    loop = AgentLoop(
                        config=config,
                        llm=llm,
                        registry=registry,
                        permission_policy=policy,
                        verifier=verifier,
                        plan_state=plan_state,
                        memory_bundle=memory_bundle,
                        on_event=on_event,
                    )
                    return await run_and_export(loop)

            loop = AgentLoop(
                config=config,
                llm=llm,
                registry=registry,
                permission_policy=policy,
                verifier=verifier,
                plan_state=plan_state,
                memory_bundle=memory_bundle,
                on_event=on_event,
            )
            return await run_and_export(loop)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "doctor":
        return cmd_doctor(env_file=args.env_file, provider=args.provider)

    if args.command == "apply-patch":
        try:
            changed = inspect_patch(args.repo, args.patch, write=args.write)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            print(f"补丁校验或应用失败 {exc}")
            return 1
        print("已应用" if args.write else "预检通过，未写入", *changed)
        return 0

    features = {}
    if args.command in ("run", "eval"):
        source = getattr(args, "requirements", None)
        try:
            items = json.loads(source.read_text(encoding="utf-8-sig")) if source else ()
            if source and (not isinstance(items, list) or not items):
                parser.error("--requirements 应为非空 JSON 数组")
            features["closeout"] = CloseoutConfig(
                hint=args.completion_hint, coverage=args.coverage or args.early_coverage or source is not None,
                early_coverage=args.early_coverage,
                budget=args.tail_budget, requirements=items,
            )
        except (OSError, ValueError) as exc:
            parser.error(f"需求清单读取失败 {exc}")
        if args.no_memory and (args.memory_file or args.memory_tag_pairs):
            parser.error("关闭记忆时不能同时指定经验文件或补充召回")
        if args.memory_file and not Path(args.memory_file).is_file():
            parser.error("指定的经验文件不存在")
        if args.read_window_chars is not None and not 0 <= args.read_window_chars <= 200000:
            parser.error("--read-window-chars 需要 0 到 200000 的整数")
        if args.retain_observation_chars is not None and not 0 <= args.retain_observation_chars <= 500000:
            parser.error("--retain-observation-chars 需要 0 到 500000 的整数")
        if (args.explore or args.explore_evidence) and args.max_steps is not None and args.max_steps < 3:
            parser.error("--explore 至少需要 3 步总预算")
        for name in ("retrieval", "edit_feedback", "read_window_chars", "retain_observation_chars"):
            if getattr(args, name) is not None:
                features[name] = getattr(args, name)
        if args.no_progress_reminder:
            features["progress_reminder"] = False
        if args.explore or args.explore_evidence:
            features["explore"] = True
        if args.explore_evidence:
            features["explore_evidence"] = True
        if args.retrieval_packages_only:
            features["retrieval_packages_only"] = True
        if args.skills or args.match_skills:
            features["skills"] = True
        if args.match_skills:
            features["match_skills"] = True
        if args.memory_tag_pairs:
            features["memory_tag_pairs"] = True

    if args.command == "run":
        if args.resume and not args.task:
            try:
                args.task = load_snapshot(args.resume).task
            except (OSError, ValueError) as exc:
                parser.error(f"无法读取检查点 {exc}")
        if not args.task:
            parser.error("请指定 --task 或 --resume")
        if args.out_patch is not None and (args.out_patch.exists() or Path(str(args.out_patch)+".json").exists()):
            print(f"补丁已存在，请换一个输出路径 {args.out_patch}")
            return 1
        config = AgentConfig.from_env(env_file=args.env_file)
        confirmed = select_and_confirm_provider(
            config=config,
            requested_provider=args.provider,
            auto_confirm=args.yes,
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
        if overrides:
            confirmed = confirmed.model_copy(update=overrides)
        if args.allow_commands and not (args.mode == "dev" and args.auto_approve_pytest
                                        and confirmed.sandbox_mode == SandboxMode.DOCKER):
            parser.error("--allow-commands 需同时指定 --mode dev --sandbox docker --auto-approve-pytest")

        if confirmed.sandbox_mode == SandboxMode.DOCKER:
            docker_status = check_docker_available(confirmed.docker_image)
            if not docker_status.ready:
                print(f"错误：Docker 沙盒不可用：{docker_status.detail}")
                return 1

        try:
            summary = asyncio.run(
                _execute_agent_run(
                    config=confirmed,
                    repo_path=args.repo,
                    task=args.task,
                    auto_approve_pytest=args.auto_approve_pytest,
                    use_mcp=args.use_mcp,
                    on_event=make_cli_event_printer(),
                    out_patch=args.out_patch,
                    development=args.mode == "dev",
                    allow_commands=args.allow_commands,
                    show_diff=args.show_diff,
                    checkpoint_path=args.resume or args.checkpoint,
                    resume=args.resume is not None,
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
        print(
            f"Budget:      steps={summary.budget.steps_used}, "
            f"tokens={summary.budget.total_tokens}, "
            f"cost=${summary.budget.total_cost_usd:.6f}"
        )
        print(f"Trace File:  {summary.trace_path}")
        if summary.closeout and confirmed.closeout.enabled:
            state = summary.closeout
            print(f"代码版本 {state.revision}，公开终检 {state.final_reason or '未执行'}，"
                  f"交卷 {state.submissions} 次，驳回 {state.rejected} 次，无效回复 {state.invalid_answers} 次")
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
        if eval_overrides:
            confirmed = confirmed.model_copy(update=eval_overrides)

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

    if args.command == "serve":
        missing = [name for name in ("fastapi", "uvicorn", "aiosqlite") if find_spec(name) is None]
        if missing:
            parser.error(f"缺少服务依赖 {', '.join(missing)}，请安装 teloop[service]。")
        import uvicorn
        from agent_harness.server import create_app

        config = AgentConfig.from_env(env_file=args.env_file, provider=args.provider)
        allowed_roots = args.allowed_root or ["benchmarks"]
        app = create_app(
            base_config=config,
            allowed_repo_roots=allowed_roots,
            db_path=args.db_path,
            max_concurrent_runs=max(1, args.max_concurrency),
        )
        print(
            f"Starting teloop FastAPI + SSE server on http://{args.host}:{args.port} "
            f"(allowed_roots={allowed_roots}, max_concurrency={max(1, args.max_concurrency)})"
        )
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

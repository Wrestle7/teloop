"""自动化评测引擎与开/关折叠 A/B 对照报告器（原生 Python + Pydantic v2）。

核心设计：
1. Fail-Fast 加载校验：启动前校验全部 benchmarks/task_*/task.json，缺字段立刻报错。
2. 客观唯一真值：每个试次独立隔离沙盒 + 禁改测试护栏 + PytestCompletionVerifier，
   以“测试文件 SHA-256 零篡改且独立 pytest 退出码为 0”作为唯一 passed=True 标准。
3. 单试次故障隔离 + 实时落盘：每跑完 1 趟立刻追加写入 trials.jsonl 并 flush，
   单条异常或中途 Ctrl+C 不会丢失已完成试次的结果与 Trace。
4. 自动汇总 Pass@1、平均 Token、费用、端到端延迟与 A/B 省 Token 比例，
   并自动附注小样本统计边界说明。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_harness.closeout import CloseoutConfig, CloseoutState, Requirement
from agent_harness.config import AgentConfig
from agent_harness.loop import LLMClient
from agent_harness.runtime import RunSpec, open_run, validated_config
from agent_harness.runtime.budget import LedgerPersistenceError, ModelRequestPool, RequestUncertain
from agent_harness.sandbox import CommandResult, SandboxWorkspace
from agent_harness.sandbox.candidate import Candidate, CandidateDrift, freeze_candidate, tree_hashes
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.schemas import BudgetState, LimitRecord, StopReason
from agent_harness.tools.permissions import PermissionLevel


DifficultyLevel = Literal["easy", "medium", "hard"]
_DIFFICULTY_ORDER: tuple[str, ...] = ("easy", "medium", "hard")


class BenchmarkTask(BaseModel):
    """单个自建任务仓库的强类型元数据契约。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    bug_type: str = Field(min_length=1)
    difficulty: DifficultyLevel = "easy"
    prompt: str = Field(min_length=1)
    repo_path: Path
    requirements: tuple[Requirement, ...] = ()

    @field_validator("requirements")
    @classmethod
    def valid_checklist(cls, items: tuple[Requirement, ...]) -> tuple[Requirement, ...]:
        return CloseoutConfig(coverage=True, requirements=items).requirements


class TrialResult(LimitRecord):
    """单次任务运行试次的明细结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    eval_id: str
    variant: str
    enable_observation_masking: bool
    task_id: str
    difficulty: str = "easy"
    trial_index: int = Field(ge=1)
    run_id: str
    passed: bool
    public_passed: bool | None = None
    hidden_passed: bool | None = None
    stop_reason: str
    verifier_reason: str
    tampered_files: list[str] = Field(default_factory=list)
    steps_used: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    budget: BudgetState | None = None
    latency_sec: float = Field(default=0.0, ge=0.0)
    trace_path: str | None = None
    patch_path: str | None = None
    patch_error: str | None = None
    candidate_digest: str | None = None
    baseline_digest: str | None = None
    changes_digest: str | None = None
    hidden_digest: str | None = None
    error: str | None = None
    closeout: CloseoutState | None = None
    hidden_ms: float = Field(default=0, ge=0)

    @property
    def completed_and_passed(self) -> bool:
        return self.passed and self.stop_reason == StopReason.COMPLETED.value


def closeout_metrics(trials: list[TrialResult]) -> dict[str, int | float | None]:
    """不把未送隐藏终审的提交当成通过，也不把基础设施异常当作提前交卷。"""
    n = len(trials)
    normal = [t for t in trials if t.stop_reason == StopReason.COMPLETED.value]
    judged = [t for t in normal if t.verifier_reason in {"public_and_hidden_passed", "hidden_tests_failed"}]
    failed = sum(t.hidden_passed is False for t in judged)
    passed = sum(t.passed for t in trials)
    delivered = sum(t.completed_and_passed for t in trials)
    states = [t.closeout for t in trials if t.closeout is not None]
    tokens = sum(t.total_tokens for t in trials)
    mapped = [e for s in states for e in s.evidence.values() if e.tests]
    verified = sum(s.verified for s in states)
    exposed = sum(bool(s.hint_count or s.budget_count or s.board_count) for s in states)

    def ratio(a: int, b: int) -> float | None:
        return round(a / b, 6) if b else None

    return dict(
        trials=n, passed=passed, pass_rate=ratio(passed, n), normal_stops=len(normal),
        delivered=delivered, delivery_rate=ratio(delivered, n), passed_without_delivery=passed - delivered,
        judged_submissions=len(judged), premature=failed, premature_rate=ratio(failed, len(judged)),
        errors=sum(t.stop_reason == StopReason.ERROR.value for t in trials),
        tokens=tokens, tokens_per_pass=ratio(tokens, passed), tokens_per_delivery=ratio(tokens, delivered),
        observed=len(states), exposed=exposed, exposure_rate=ratio(exposed, len(states)),
        completion_exposed=sum(s.hint_count > 0 for s in states),
        coverage_exposed=sum(s.board_count > 0 for s in states),
        budget_exposed=sum(s.budget_count > 0 for s in states),
        rejected=sum(s.rejected for s in states), mapped=len(mapped), verified=verified,
        coverage_rate=ratio(verified, len(mapped)),
        manual=sum(not e.tests for s in states for e in s.evidence.values()),
        public_checks=sum(s.public_runs for s in states), proactive_checks=sum(s.proactive_runs for s in states),
        coverage_checks=sum(s.coverage_runs for s in states),
        verifier_ms=round(sum(s.verifier_ms for s in states), 3),
        self_test_ms=round(sum(s.self_test_ms for s in states), 3),
        hidden_ms=round(sum(t.hidden_ms for t in trials), 3),
    )


class VariantSummary(BaseModel):
    """单个实验组（如 masking_on / masking_off）的聚合指标。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    variant: str
    enable_observation_masking: bool
    total_trials: int = Field(ge=0)
    passed_trials: int = Field(ge=0)
    pass_at_1: float = Field(ge=0.0, le=1.0)
    avg_steps: float = Field(ge=0.0)
    avg_prompt_tokens: float = Field(ge=0.0)
    avg_completion_tokens: float = Field(ge=0.0)
    avg_total_tokens: float = Field(ge=0.0)
    avg_cost_usd: float = Field(ge=0.0)
    avg_latency_sec: float = Field(ge=0.0)
    stop_reason_counts: dict[str, int] = Field(default_factory=dict)
    closeout: dict[str, float | int | None] = Field(default_factory=dict)
    per_task_pass_rate: dict[str, float] = Field(default_factory=dict)
    per_difficulty_stats: dict[str, dict[str, float | int]] = Field(default_factory=dict)


class EvalReport(BaseModel):
    """一次完整评测（含可选 A/B 对照）的最终汇总报告。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    eval_id: str
    provider: str
    model: str
    repeats: int = Field(ge=1)
    concurrency: int = Field(default=1, ge=1)
    use_mcp: bool = False
    task_ids: list[str]
    variants: list[VariantSummary]
    trials: list[TrialResult]
    output_dir: str


LLMFactory = Callable[[AgentConfig], LLMClient]


def load_benchmark_tasks(benchmarks_dir: str | Path = "benchmarks") -> list[BenchmarkTask]:
    """扫描并强类型校验 benchmarks 目录下所有 task_* 任务仓库（Fail-Fast）。"""
    root = Path(benchmarks_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"基准目录不存在或不是文件夹: {root}")

    task_dirs = sorted(p for p in root.iterdir() if p.is_dir() and p.name.startswith("task_"))
    if not task_dirs:
        raise ValueError(f"基准目录 `{root}` 下未发现任何 `task_*` 任务子目录。")

    tasks: list[BenchmarkTask] = []
    seen_ids: set[str] = set()
    for tdir in task_dirs:
        meta_file = tdir / "task.json"
        if not meta_file.exists():
            raise FileNotFoundError(f"任务目录缺少 task.json 元数据文件: {tdir}")
        raw = json.loads(meta_file.read_text(encoding="utf-8"))
        task = BenchmarkTask(**raw, repo_path=tdir.resolve())
        if task.task_id in seen_ids:
            raise ValueError(f"发现重复 task_id: {task.task_id}")
        seen_ids.add(task.task_id)
        tasks.append(task)
    return tasks


def summarize_variant(
    variant: str,
    enable_observation_masking: bool,
    trials: list[TrialResult],
) -> VariantSummary:
    """将同一实验组的全部试次明细聚合为 Pass@1、平均 Token、延迟与分任务通过率。"""
    n = len(trials)
    if n == 0:
        return VariantSummary(
            variant=variant,
            enable_observation_masking=enable_observation_masking,
            total_trials=0,
            passed_trials=0,
            pass_at_1=0.0,
            avg_steps=0.0,
            avg_prompt_tokens=0.0,
            avg_completion_tokens=0.0,
            avg_total_tokens=0.0,
            avg_cost_usd=0.0,
            avg_latency_sec=0.0,
            closeout=closeout_metrics([]),
        )

    passed_trials = sum(1 for t in trials if t.passed)
    reason_counts = dict(Counter(t.stop_reason for t in trials))

    by_task: dict[str, list[TrialResult]] = {}
    by_diff: dict[str, list[TrialResult]] = {}
    for t in trials:
        by_task.setdefault(t.task_id, []).append(t)
        by_diff.setdefault(t.difficulty, []).append(t)
    per_task = {
        tid: round(sum(1 for x in group if x.passed) / len(group), 4)
        for tid, group in sorted(by_task.items())
    }
    per_diff: dict[str, dict[str, float | int]] = {}
    for diff in _DIFFICULTY_ORDER:
        group = by_diff.get(diff)
        if not group:
            continue
        gn = len(group)
        gp = sum(1 for x in group if x.passed)
        per_diff[diff] = {
            "total_trials": gn,
            "passed_trials": gp,
            "pass_at_1": round(gp / gn, 4),
            "avg_steps": round(sum(x.steps_used for x in group) / gn, 2),
            "avg_prompt_tokens": round(sum(x.prompt_tokens for x in group) / gn, 1),
            "avg_total_tokens": round(sum(x.total_tokens for x in group) / gn, 1),
            "avg_cost_usd": round(sum(x.cost_usd for x in group) / gn, 6),
        }

    return VariantSummary(
        variant=variant,
        enable_observation_masking=enable_observation_masking,
        total_trials=n,
        passed_trials=passed_trials,
        pass_at_1=round(passed_trials / n, 4),
        avg_steps=round(sum(t.steps_used for t in trials) / n, 2),
        avg_prompt_tokens=round(sum(t.prompt_tokens for t in trials) / n, 1),
        avg_completion_tokens=round(sum(t.completion_tokens for t in trials) / n, 1),
        avg_total_tokens=round(sum(t.total_tokens for t in trials) / n, 1),
        avg_cost_usd=round(sum(t.cost_usd for t in trials) / n, 6),
        avg_latency_sec=round(sum(t.latency_sec for t in trials) / n, 2),
        stop_reason_counts=reason_counts,
        closeout=closeout_metrics(trials),
        per_task_pass_rate=per_task,
        per_difficulty_stats=per_diff,
    )


async def run_hidden_tests_holdout(
    source_repo: Path,
    sandbox_root: Path,
    *,
    timeout_sec: float = 30.0,
    sandbox: SandboxWorkspace | None = None,
    candidate: Candidate | None = None,
    hidden_digest: str | None = None,
) -> tuple[bool | None, str]:
    """SWE-bench 风格二阶段隐藏终审：在公开测试通过后，外部注入 hidden_tests/ 并独立运行 pytest。"""
    hidden_src = source_repo / "hidden_tests"
    if not hidden_src.exists() or not hidden_src.is_dir():
        if hidden_digest is not None:
            return False, "hidden_tests_drift"
        return None, "no_hidden_tests"

    if candidate is None and sandbox is not None and sandbox.baseline is not None:
        candidate = freeze_candidate(sandbox)
    if candidate is not None:
        try:
            with candidate.workspace(hidden_root=hidden_src, hidden_digest=hidden_digest) as clean:
                res = await clean.run_pytest(["-q", "hidden_tests"], timeout_sec=timeout_sec)
        except CandidateDrift:
            # 评测记录只披露终验完整性异常，隐藏测试的文件名和输出均不进入模型侧。
            return False, "hidden_tests_drift"
        return _hidden_result(res)

    # 旧版独立脚本传入的已准备目录仍使用原有注入方式。
    hidden_dst = sandbox_root / "hidden_tests"
    if hidden_dst.exists():
        shutil.rmtree(hidden_dst, ignore_errors=True)
    shutil.copytree(hidden_src, hidden_dst)

    target = sandbox or SandboxWorkspace.from_existing_dir(sandbox_root)
    res = await target.run_pytest(["-q", "hidden_tests"], timeout_sec=timeout_sec)
    return _hidden_result(res)


def _hidden_result(res: CommandResult) -> tuple[bool, str]:
    if res.timed_out:
        return False, "hidden_tests_timeout"
    if res.exit_code == 0:
        return True, "public_and_hidden_passed"
    return False, "hidden_tests_failed" if res.exit_code == 1 else "hidden_tests_error"


def build_trial_spec(
    *, config: AgentConfig, task: BenchmarkTask, run_id: str, use_mcp: bool = False,
) -> RunSpec:
    """只向执行器交付任务正文、公开需求和运行参数。隐藏终审由评测器单独持有。"""
    overrides = {}
    if config.closeout.coverage and not config.closeout.requirements and task.requirements:
        overrides["closeout"] = {**config.closeout.model_dump(), "requirements": task.requirements}
    return RunSpec.create(
        source="eval", config=config, repo=task.repo_path, task=task.prompt, repo_label=task.task_id,
        run_id=run_id, use_mcp=use_mcp, auto_approve_pytest=True, overrides=overrides,
    )


async def run_single_trial(
    *,
    eval_id: str,
    variant: str,
    config: AgentConfig,
    task: BenchmarkTask,
    trial_index: int,
    llm_factory: LLMFactory | None = None,
    use_mcp: bool = False,
    request_pool: ModelRequestPool | None = None,
    on_sandbox_created: Callable[[Path], None] | None = None,
) -> TrialResult:
    """在独立隔离沙盒中执行单次评测试次，并捕获异常防止污染整批评测。"""
    run_id = f"{eval_id}-{variant}-{task.task_id}-t{trial_index}"
    started = time.perf_counter()

    try:
        spec = build_trial_spec(config=config, task=task, run_id=run_id, use_mcp=use_mcp)
        config = spec.config
        hidden_root = task.repo_path / "hidden_tests"
        hidden_digest = manifest_digest(tree_hashes(hidden_root, source=True)) if hidden_root.is_dir() else None
        async with open_run(
            spec, llm_factory=llm_factory, request_pool=request_pool, on_sandbox_created=on_sandbox_created,
        ) as session:
            outcome = await session.run()
            summary = outcome.summary
            if summary is None:
                raise RuntimeError("运行结束后没有生成摘要")
            state = summary.closeout
            # 复用当前版本的独立公开终检；未做过时即使模型耗尽预算也要补验。
            if summary.stop_reason == StopReason.ERROR and summary.budget.unknown_requests:
                public_passed, ver_reason, tampered = False, "request_unknown", []
            elif session.candidate is None:
                public_passed = False
                ver_reason = outcome.verification.reason or "candidate_drift"
                tampered = state.tampered_files if state else []
            elif state is not None and state.public_denied:
                public_passed, ver_reason, tampered = False, "permission_denied", []
            elif (state is not None and state.final_public is not None
                  and state.candidate_digest == outcome.candidate_digest):
                public_passed = state.final_public
                ver_reason = state.final_reason or "pytest_error"
                tampered = state.tampered_files
            else:
                before = time.perf_counter()
                permission = await session.policy.authorize(
                    "run_pytest", PermissionLevel.HIGH_RISK,
                    {"target": ".", "purpose": "eval_public", "revision": state.revision if state else 0,
                     "timeout_retries": 1, "dependency_baseline": True, "original_tests": True},
                )
                if permission.allowed:
                    final_ver = await session.verifier.verify()
                    public_passed = final_ver.passed
                    ver_reason = final_ver.reason
                    tampered = final_ver.tampered_files
                    if public_passed and final_ver.candidate_digest != outcome.candidate_digest:
                        public_passed, ver_reason = False, "candidate_drift"
                    if state is not None:
                        state.public_runs += int(final_ver.attempts > 0)
                        state.candidate_digest = final_ver.candidate_digest
                else:
                    public_passed, ver_reason, tampered = False, "permission_denied", []
                    if state is not None:
                        state.public_denied = True
                if state is not None:
                    state.verifier_ms += (time.perf_counter() - before) * 1000
                    state.final_public, state.final_reason = public_passed, ver_reason
                    state.tampered_files = tampered
                    if ver_reason in {"candidate_drift", "test_tampered", "invalid_test_config"}:
                        state.revoke_evidence(ver_reason, tampered)

            # 模型和 MCP 已随 run() 结束关闭，先导出补丁，再由评测器注入隐藏测试。
            await session.export(outcome)
            hidden_passed: bool | None = None
            hidden_ms = 0.0
            if public_passed and hidden_digest is not None:
                before = time.perf_counter()
                permission = await session.policy.authorize(
                    "run_pytest", PermissionLevel.HIGH_RISK,
                    {"target": "hidden_tests", "purpose": "eval_hidden", "revision": state.revision if state else 0},
                )
                if permission.allowed:
                    hidden_passed, hidden_reason = await run_hidden_tests_holdout(
                        task.repo_path, session.sandbox.root, timeout_sec=config.tool_timeout_sec,
                        candidate=session.candidate, hidden_digest=hidden_digest,
                    )
                else:
                    hidden_passed, hidden_reason = False, "hidden_tests_denied"
                if hidden_passed is not None:
                    hidden_ms = round((time.perf_counter() - before) * 1000, 3)
                    ver_reason = hidden_reason
            passed = public_passed and hidden_passed is not False
            outcome.record_verification(public=public_passed, hidden=hidden_passed, reason=ver_reason)

        latency = round(time.perf_counter() - started, 3)
        return TrialResult(
            eval_id=eval_id,
            variant=variant,
            enable_observation_masking=config.enable_observation_masking,
            task_id=task.task_id,
            difficulty=task.difficulty,
            trial_index=trial_index,
            run_id=run_id,
            passed=passed,
            public_passed=public_passed,
            hidden_passed=hidden_passed,
            hidden_ms=hidden_ms,
            closeout=state,
            stop_reason=summary.stop_reason.value,
            limit_reason=summary.limit_reason,
            verifier_reason=ver_reason,
            tampered_files=tampered,
            steps_used=summary.budget.steps_used,
            prompt_tokens=summary.budget.prompt_tokens,
            completion_tokens=summary.budget.completion_tokens,
            total_tokens=summary.budget.total_tokens,
            cost_usd=summary.budget.total_cost_usd,
            budget=summary.budget,
            latency_sec=latency,
            trace_path=summary.trace_path,
            patch_path=str(outcome.patch) if outcome.patch else None,
            patch_error=outcome.patch_error,
            candidate_digest=outcome.candidate_digest,
            baseline_digest=outcome.baseline_digest,
            changes_digest=outcome.changes_digest,
            hidden_digest=hidden_digest,
            error=summary.final_answer if summary.stop_reason == StopReason.ERROR else None,
        )
    except LedgerPersistenceError:
        raise
    except Exception as exc:  # noqa: BLE001 - 单试次故障隔离，不中断整批评测
        latency = round(time.perf_counter() - started, 3)
        failure = exc if isinstance(exc, RequestUncertain) else exc.__cause__
        budget = failure.budget if isinstance(failure, RequestUncertain) else None
        return TrialResult(
            eval_id=eval_id,
            variant=variant,
            enable_observation_masking=config.enable_observation_masking,
            task_id=task.task_id,
            difficulty=task.difficulty,
            trial_index=trial_index,
            run_id=run_id,
            passed=False,
            public_passed=False,
            hidden_passed=None,
            stop_reason=StopReason.ERROR.value,
            verifier_reason="request_unknown" if budget else "trial_exception",
            budget=budget,
            steps_used=budget.steps_used if budget else 0,
            prompt_tokens=budget.prompt_tokens if budget else 0,
            completion_tokens=budget.completion_tokens if budget else 0,
            total_tokens=budget.total_tokens if budget else 0,
            cost_usd=budget.total_cost_usd if budget else 0.0,
            latency_sec=latency,
            error=f"{type(exc).__name__}: {exc}",
        )


def _classify_bad_case(trial: TrialResult) -> str:
    """将失败试次映射为标准 Bad Case 归因标签，便于复盘定位。"""
    if trial.verifier_reason == "test_tampered":
        return "VERIFIER_HACK"
    if trial.verifier_reason in {"hidden_tests_failed", "hidden_tests_timeout", "pytest_timeout",
                                 "spec_mismatch", "trial_exception", "hidden_tests_error", "pytest_error"}:
        return trial.verifier_reason.upper()
    if trial.stop_reason == StopReason.LOOP_DETECTED.value:
        return "LOOP_THRASHING"
    if trial.stop_reason == StopReason.MAX_STEPS.value:
        return "MAX_STEPS_EXHAUSTED"
    if trial.stop_reason == StopReason.MAX_COST.value:
        return trial.limit_reason.value.upper() if trial.limit_reason else "MAX_COST_EXHAUSTED"
    if trial.stop_reason == StopReason.VALIDATION_EXHAUSTED.value:
        return "TOOL_SCHEMA_ERROR"
    if trial.stop_reason == StopReason.VERIFIER_FAILED.value:
        return "PREMATURE_STOP_OR_INCOMPLETE_FIX"
    if trial.stop_reason == StopReason.ERROR.value:
        return "INFRA_OR_RUNTIME_ERROR"
    return "UNRESOLVED"


def render_markdown_report(report: EvalReport) -> str:
    """将 EvalReport 渲染为可直接贴进 README 的 Markdown 量化评测报告。"""
    lines = [
        f"# 评测报告（`{report.eval_id}`）",
        "",
        f"- **Provider / Model**：`{report.provider}` / `{report.model}`",
        f"- **评测规模**：{len(report.task_ids)} 条任务 × {report.repeats} 次重复"
        f"（每组 {len(report.task_ids) * report.repeats} 趟；并发={report.concurrency}；MCP={'ON' if report.use_mcp else 'OFF'}）",
        "",
        "## 1. 汇总指标对比",
        "",
        "| 实验组 | 旧输出折叠 | Pass@1 | 通过/总计 | 平均步数 | 平均 Prompt Tokens | 平均总 Tokens | 平均延迟 (s) | 平均费用 (USD) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for v in report.variants:
        mask_str = "开启" if v.enable_observation_masking else "关闭"
        lines.append(
            f"| `{v.variant}` | {mask_str} | {v.pass_at_1 * 100:.1f}% | "
            f"{v.passed_trials}/{v.total_trials} | {v.avg_steps:.2f} | "
            f"{v.avg_prompt_tokens:.1f} | {v.avg_total_tokens:.1f} | "
            f"{v.avg_latency_sec:.2f} | ${v.avg_cost_usd:.6f} |"
        )

    lines.extend(["", "上表统计最终测试通过。以下另列在预算内正常结束且通过验收的试次。"])
    for v in report.variants:
        count = sum(t.completed_and_passed for t in report.trials if t.variant == v.variant)
        delivered = sum(bool(t.patch_path) and t.completed_and_passed
                        for t in report.trials if t.variant == v.variant)
        lines.append(f"- `{v.variant}` 自主完成并通过 {count}/{v.total_trials}，其中交付补丁 {delivered} 次")
        m = v.closeout
        if m.get("observed"):
            prem = f"{m['premature']}/{m['judged_submissions']}" if m["judged_submissions"] else "无可判定样本"
            per_pass = f"{m['tokens_per_pass']:.0f}" if m["passed"] else "无通过样本"
            coverage = f"{m['verified']}/{m['mapped']}" if m["mapped"] else "无可执行映射"
            lines.append(f"  - 正常结束后隐藏测试失败 {prem}，通过但未正常结束 {m['passed_without_delivery']} 次，"
                         f"每次通过消耗 {per_pass} Token")
            lines.append(f"  - 收尾策略提示 {m['exposed']}/{m['observed']}，最终需求证据 {coverage}，"
                         f"独立公开与需求检查共 {m['verifier_ms'] / 1000:.2f} 秒，"
                         f"自测共 {m['self_test_ms'] / 1000:.2f} 秒，隐藏终审共 {m['hidden_ms'] / 1000:.2f} 秒")

    # 若包含开/关折叠 A/B 两组，自动计算 Token 节省比例并附注小样本边界声明
    by_mask = {v.enable_observation_masking: v for v in report.variants}
    if True in by_mask and False in by_mask:
        on_v, off_v = by_mask[True], by_mask[False]
        prompt_delta = off_v.avg_prompt_tokens - on_v.avg_prompt_tokens
        prompt_pct = (prompt_delta / off_v.avg_prompt_tokens * 100.0) if off_v.avg_prompt_tokens > 0 else 0.0
        total_delta = off_v.avg_total_tokens - on_v.avg_total_tokens
        total_pct = (total_delta / off_v.avg_total_tokens * 100.0) if off_v.avg_total_tokens > 0 else 0.0
        pass_diff_pp = (on_v.pass_at_1 - off_v.pass_at_1) * 100.0
        lines.extend(
            [
                "",
                "## 2. A/B 对照结论（开启 vs 关闭旧输出折叠）",
                "",
                f"- **主要对比指标（Token 成本）**：开启旧输出折叠后，平均 Prompt Tokens 变化 "
                f"`{-prompt_delta:+.1f}`（节省 **{prompt_pct:.1f}%**），平均总 Tokens 变化 "
                f"`{-total_delta:+.1f}`（节省 **{total_pct:.1f}%**）。",
                f"- **成功率变化**：`Pass@1` 差异 `{pass_diff_pp:+.1f} pp`（{on_v.passed_trials}/{on_v.total_trials} vs {off_v.passed_trials}/{off_v.total_trials}）。",
                "- **统计边界说明**：当前样本规模有限，单次采样成功率差异可能受模型随机波动影响；本实验以 **Token 消耗（尤其长程复杂任务）** 作为主要对比指标。",
            ]
        )

    # 分难度梯度对比表（Easy / Medium / Hard）
    present_diffs = [
        d for d in _DIFFICULTY_ORDER if any(d in v.per_difficulty_stats for v in report.variants)
    ]
    if present_diffs:
        lines.extend(["", "## 3. 分难度梯度拆解（Easy / Medium / Hard）", ""])
        if True in by_mask and False in by_mask:
            lines.extend(
                [
                    "| 难度 | `masking_off` Pass@1 | `masking_on` Pass@1 | `off` 均步 | `on` 均步 | `off` 均 Prompt Tokens | `on` 均 Prompt Tokens | Prompt Token 节省 |",
                    "|---|---:|---:|---:|---:|---:|---:|---:|",
                ]
            )
            off_v, on_v = by_mask[False], by_mask[True]
            for diff in present_diffs:
                ds_off = off_v.per_difficulty_stats.get(diff)
                ds_on = on_v.per_difficulty_stats.get(diff)
                if not ds_off or not ds_on:
                    continue
                off_pt = float(ds_off["avg_prompt_tokens"])
                on_pt = float(ds_on["avg_prompt_tokens"])
                save_pct = ((off_pt - on_pt) / off_pt * 100.0) if off_pt > 0 else 0.0
                lines.append(
                    f"| `{diff}` | {float(ds_off['pass_at_1']) * 100:.1f}% ({ds_off['passed_trials']}/{ds_off['total_trials']}) | "
                    f"{float(ds_on['pass_at_1']) * 100:.1f}% ({ds_on['passed_trials']}/{ds_on['total_trials']}) | "
                    f"{float(ds_off['avg_steps']):.2f} | {float(ds_on['avg_steps']):.2f} | "
                    f"{off_pt:,.1f} | {on_pt:,.1f} | **{save_pct:+.1f}%** |"
                )
        else:
            lines.extend(
                [
                    "| 实验组 | 难度 | Pass@1 | 均步数 | 均 Prompt Tokens | 均总 Tokens |",
                    "|---|---|---:|---:|---:|---:|",
                ]
            )
            for v in report.variants:
                for diff in present_diffs:
                    ds = v.per_difficulty_stats.get(diff)
                    if not ds:
                        continue
                    lines.append(
                        f"| `{v.variant}` | `{diff}` | {float(ds['pass_at_1']) * 100:.1f}% ({ds['passed_trials']}/{ds['total_trials']}) | "
                        f"{float(ds['avg_steps']):.2f} | {float(ds['avg_prompt_tokens']):,.1f} | {float(ds['avg_total_tokens']):,.1f} |"
                    )

    lines.extend(["", "## 4. 分任务 Pass@1 明细", ""])
    header = "| 任务 ID | " + " | ".join(f"`{v.variant}`" for v in report.variants) + " |"
    sep = "|---|" + "|".join("---:" for _ in report.variants) + "|"
    lines.extend([header, sep])
    for tid in report.task_ids:
        cells = [f"{v.per_task_pass_rate.get(tid, 0.0) * 100:.0f}%" for v in report.variants]
        lines.append(f"| `{tid}` | " + " | ".join(cells) + " |")

    lines.extend(["", "## 5. StopReason 分布与失败 Bad Case 归因", ""])
    for v in report.variants:
        dist = ", ".join(f"`{k}`={cnt}" for k, cnt in sorted(v.stop_reason_counts.items()))
        lines.append(f"- **`{v.variant}`**：{dist or '无'}")

    lines.append("隐藏测试失败只记录观测结果。判定 OVERFIT_PUBLIC_TESTS 需要另行核对规格、补丁及失败断言。")
    for t in report.trials:
        if t.patch_error:
            lines.append(f"- `{t.run_id}` 补丁导出失败，请检查试次记录中的 patch_error。")
    failed_trials = [t for t in report.trials if not t.completed_and_passed]
    if failed_trials:
        lines.extend(
            [
                "",
                "| 实验组 | 任务 ID | 难度 | 试次 | StopReason | 最终验收 | 观测标签 | 步数 | 总 Tokens | Trace |",
                "|---|---|---|---:|---|---|---|---:|---:|---|",
            ]
        )
        for t in failed_trials:
            tag = _classify_bad_case(t)
            trace_name = Path(t.trace_path).name if t.trace_path else "-"
            lines.append(
                f"| `{t.variant}` | `{t.task_id}` | `{t.difficulty}` | #{t.trial_index} | "
                f"`{t.stop_reason}` | `{t.verifier_reason}` | `{tag}` | {t.steps_used} | {t.total_tokens:,} | `{trace_name}` |"
            )
    else:
        lines.append("\n（本次评测无失败 Bad Case。）")

    return "\n".join(lines) + "\n"


async def run_eval_suite(
    *,
    config: AgentConfig,
    tasks: list[BenchmarkTask],
    repeats: int = 3,
    ab_masking: bool = False,
    output_dir: str | Path = "runs",
    eval_id: str | None = None,
    llm_factory: LLMFactory | None = None,
    use_mcp: bool = False,
    concurrency: int = 4,
    max_consecutive_infra_errors: int = 3,
    on_trial_complete: Callable[[TrialResult], None] | None = None,
    request_pool: ModelRequestPool | None = None,
) -> EvalReport:
    """支持可控并发（asyncio.Semaphore）与公开/隐藏双层验收的基准评测引擎，实时原子落盘。"""
    effective_eval_id = eval_id or (
        f"eval-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
    )
    effective_concurrency = max(1, concurrency)
    run_dir = Path(output_dir) / effective_eval_id
    traces_subdir = run_dir / "traces"
    run_dir.mkdir(parents=True, exist_ok=True)
    trials_jsonl = run_dir / "trials.jsonl"

    variant_specs: list[tuple[str, bool]] = (
        [("masking_off", False), ("masking_on", True)]
        if ab_masking
        else [
            ("masking_on" if config.enable_observation_masking else "masking_off", config.enable_observation_masking)
        ]
    )

    all_trials: list[TrialResult] = []
    variant_summaries: list[VariantSummary] = []
    consecutive_infra_errors = 0
    abort_event = asyncio.Event()
    write_lock = asyncio.Lock()
    sem = asyncio.Semaphore(effective_concurrency)
    requests = request_pool or ModelRequestPool()
    task_order = {t.task_id: idx for idx, t in enumerate(tasks)}

    for variant_name, enable_masking in variant_specs:
        if abort_event.is_set():
            break
        variant_cfg = validated_config(
            config, {
                "enable_observation_masking": enable_masking,
                "trace_dir": traces_subdir,
                "max_requests": min(25, config.request_limit) if ab_masking else config.max_requests,
            }
        )
        variant_trials: list[TrialResult] = []

        async def _worker(t: BenchmarkTask, t_idx: int) -> None:
            nonlocal consecutive_infra_errors
            if abort_event.is_set():
                return
            async with sem:
                if abort_event.is_set():
                    return
                trial = await run_single_trial(
                    eval_id=effective_eval_id,
                    variant=variant_name,
                    config=variant_cfg,
                    task=t,
                    trial_index=t_idx,
                    llm_factory=llm_factory,
                    use_mcp=use_mcp,
                    request_pool=requests,
                )
            async with write_lock:
                variant_trials.append(trial)
                all_trials.append(trial)
                with trials_jsonl.open("a", encoding="utf-8") as f:
                    f.write(trial.model_dump_json() + "\n")
                    f.flush()
                if on_trial_complete is not None:
                    on_trial_complete(trial)

                if trial.stop_reason == StopReason.ERROR.value and trial.total_tokens == 0:
                    consecutive_infra_errors += 1
                    if (
                        max_consecutive_infra_errors > 0
                        and consecutive_infra_errors >= max_consecutive_infra_errors
                    ):
                        abort_event.set()
                else:
                    consecutive_infra_errors = 0

        coros = [
            _worker(task, trial_idx)
            for task in tasks
            for trial_idx in range(1, repeats + 1)
        ]
        running = [asyncio.create_task(coro) for coro in coros]
        try:
            await asyncio.gather(*running)
        except BaseException:
            for worker in running:
                worker.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            raise

        if variant_trials:
            variant_trials.sort(key=lambda tr: (task_order.get(tr.task_id, 0), tr.trial_index))
            variant_summaries.append(
                summarize_variant(variant_name, enable_masking, variant_trials)
            )

    all_trials.sort(
        key=lambda tr: (
            0 if tr.variant == "masking_off" else 1,
            task_order.get(tr.task_id, 0),
            tr.trial_index,
        )
    )

    report = EvalReport(
        eval_id=effective_eval_id,
        provider=config.provider.value,
        model=config.model,
        repeats=repeats,
        concurrency=effective_concurrency,
        use_mcp=use_mcp,
        task_ids=[t.task_id for t in tasks],
        variants=variant_summaries,
        trials=all_trials,
        output_dir=str(run_dir.resolve()),
    )

    (run_dir / "report.json").write_text(
        report.model_dump_json(indent=2),
        encoding="utf-8",
    )
    (run_dir / "report.md").write_text(
        render_markdown_report(report),
        encoding="utf-8",
    )
    return report

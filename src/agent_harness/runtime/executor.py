"""共享装配与资源所有权。公开检查和评测方的隐藏终验使用同一候选版本。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
import subprocess
from typing import Any

from agent_harness.config import AgentConfig
from agent_harness.loop import (
    AgentLoop, LLMClient, OpenAICompatibleLLMClient, PytestCompletionVerifier, make_no_test_edit_guard,
)
from agent_harness.loop.checkpoint import Checkpoint
from agent_harness.memory import ConflictPolicy, LightweightMemoryManager, MemoryBundle
from agent_harness.plan import PlanState, create_plan_tool
from agent_harness.runtime.spec import RunSpec
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import Candidate, CandidateDrift, freeze_candidate
from agent_harness.sandbox.patch import export_patch
from agent_harness.schemas import RunSummary, StopReason
from agent_harness.tools import (
    AutoApprovePolicy, InteractivePermissionPolicy, PermissionPolicy,
    StdioMCPClient, ToolRegistry, WriteGuardFn, create_builtin_registry,
)
from agent_harness.tools.development import register_development
from agent_harness.trace import TraceEventCallback

LLMFactory = Callable[[AgentConfig], LLMClient]
PolicyFactory = Callable[[WriteGuardFn | None], PermissionPolicy]


class ControlState(StrEnum):
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    NEEDS_RECONCILIATION = "needs_reconciliation"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    FINALIZING = "finalizing"
    FINISHED = "finished"
    ERROR = "error"


class ArtifactState(StrEnum):
    NO_CHANGES = "no_changes"
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    CONFLICT = "conflict"


class CheckState(StrEnum):
    NOT_RUN = "not_run"
    PASSED = "passed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    DENIED = "denied"
    NOT_APPLICABLE = "not_applicable"
    ERROR = "error"


def _checked(passed: bool | None, reason: str) -> CheckState:
    if passed is True:
        return CheckState.PASSED
    if "denied" in reason:
        return CheckState.DENIED
    if "timeout" in reason:
        return CheckState.TIMEOUT
    if "error" in reason or reason == "pytest_environment":
        return CheckState.ERROR
    return CheckState.FAILED if passed is False else CheckState.NOT_RUN


@dataclass(slots=True)
class Verification:
    revision: int = 0
    public: CheckState = CheckState.NOT_RUN
    hidden: CheckState = CheckState.NOT_APPLICABLE
    requirements: dict[str, str] = field(default_factory=dict)
    reason: str = ""


@dataclass(slots=True)
class RunOutcome:
    """控制状态、模型停止、验证与交付互不覆盖。异常和取消时允许尚无摘要。"""

    control: ControlState = ControlState.RUNNING
    summary: RunSummary | None = None
    verification: Verification = field(default_factory=Verification)
    artifact: ArtifactState = ArtifactState.NO_CHANGES
    patch: Path | None = None
    patch_error: str | None = None
    candidate_digest: str | None = None
    baseline_digest: str | None = None
    changes_digest: str | None = None

    @property
    def stop_reason(self) -> StopReason | None:
        return self.summary.stop_reason if self.summary else None

    def record_verification(self, *, public: bool | None, hidden: bool | None, reason: str) -> None:
        state = self.verification
        state.public = _checked(public, reason)
        if hidden is not None:
            state.hidden = _checked(hidden, reason)
        elif public:
            state.hidden = CheckState.NOT_APPLICABLE
        state.reason = reason
        if self.summary and self.summary.closeout:
            closeout = self.summary.closeout
            state.revision = closeout.revision
            state.requirements = {k: v.status for k, v in closeout.evidence.items()}


@dataclass(slots=True, kw_only=True)
class RunSession:
    spec: RunSpec
    sandbox: SandboxWorkspace
    verifier: PytestCompletionVerifier
    registry: ToolRegistry
    policy: PermissionPolicy
    plan_state: PlanState | None
    memory_bundle: MemoryBundle | None = field(repr=False)
    loop: AgentLoop | None = None
    candidate: Candidate | None = field(default=None, repr=False)
    outcome: RunOutcome = field(default_factory=RunOutcome)
    _resources: AsyncExitStack = field(repr=False)
    _llm_factory: LLMFactory = field(repr=False)
    _on_event: TraceEventCallback | None = field(repr=False)
    _closed: bool = False

    def effective_config(self) -> dict[str, Any]:
        tools = {item.name: item.permission_level.value for item in self.registry.list_specs()}
        return {
            **self.spec.public_config(), "binding_digest": self.spec.binding_digest,
            "tools": sorted(tools), "permissions": tools, "policy": type(self.policy).__name__,
        }

    async def run(self) -> RunOutcome:
        if self._closed or self.loop is not None or self.outcome.control != ControlState.RUNNING:
            raise RuntimeError("运行会话已结束或已启动")
        out = self.outcome
        try:
            try:
                # 延迟到真正执行时才创建客户端，离线配置检查不需要 API Key。
                llm = self._llm_factory(self.spec.config)
                close = getattr(llm, "aclose", None)
                if callable(close):
                    self._resources.push_async_callback(close)
                checkpoint = None
                if self.spec.checkpoint_path is not None:
                    checkpoint = Checkpoint(self.spec.checkpoint_path, self.sandbox, resume=self.spec.resume)
                self.loop = AgentLoop(
                    config=self.spec.config, llm=llm, registry=self.registry, permission_policy=self.policy,
                    verifier=self.verifier, plan_state=self.plan_state, memory_bundle=self.memory_bundle,
                    on_event=self._on_event, checkpoint=checkpoint, runtime_config=self.effective_config,
                    verify_at_limit=self.spec.source == "managed",
                )
                out.summary = await self.loop.run(self.spec.task, run_id=self.spec.run_id)
            finally:
                # 先关闭模型和 stdio MCP，再将沙盒交还给评测方注入隐藏测试。
                await self._resources.aclose()
            out.control = ControlState.FINALIZING
            state = out.summary.closeout
            try:
                candidate = freeze_candidate(self.sandbox)
                if state and state.candidate_digest and state.candidate_digest != candidate.digest:
                    raise CandidateDrift(list(candidate.changes), "candidate_drift")
            except CandidateDrift as exc:
                out.artifact = ArtifactState.CONFLICT
                out.patch_error = str(exc)
                if state is not None:
                    state.revoke_evidence(exc.reason, exc.files)
                out.record_verification(public=False, hidden=None, reason=exc.reason)
            else:
                self.candidate = candidate
                out.candidate_digest = candidate.digest
                out.baseline_digest = candidate.baseline_digest
                out.changes_digest = candidate.changes_digest
                if candidate.changes:
                    out.artifact = ArtifactState.PENDING
            if state is not None:
                out.record_verification(public=state.final_public, hidden=None, reason=state.final_reason or "")
            if self.spec.source == "eval":
                out.verification.hidden = CheckState.NOT_RUN
            if self.spec.source == "cli" and (
                self.spec.out_patch is not None or self.spec.show_diff or self.spec.development
            ):
                await self.export(out)
            out.control = ControlState.ERROR if out.stop_reason == StopReason.ERROR else ControlState.FINISHED
            return out
        except asyncio.CancelledError:
            out.control = ControlState.CANCELLED
            raise
        except Exception:
            out.control = ControlState.ERROR
            raise

    async def export(self, outcome: RunOutcome) -> None:
        """导出当前会话的净变化，交付错误与模型停止原因分别记录。"""
        if self._closed or outcome is not self.outcome or outcome.summary is None:
            raise RuntimeError("只能导出本次运行产生的候选版本")
        if outcome.artifact in {ArtifactState.READY, ArtifactState.NO_CHANGES, ArtifactState.CONFLICT}:
            return
        candidate = self.candidate
        if candidate is None or candidate.digest != outcome.candidate_digest:
            raise RuntimeError("当前交付对象与运行结束时的候选版本不一致")
        destination = self.spec.out_patch or (
            self.spec.config.trace_dir / "patches" / f"{outcome.summary.run_id}.patch"
        )
        try:
            outcome.patch = await asyncio.to_thread(
                export_patch, dict(candidate.changes), destination, baseline_digest=candidate.baseline_digest,
            )
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            outcome.artifact = ArtifactState.FAILED
            outcome.patch_error = str(exc)
        else:
            outcome.artifact = ArtifactState.READY if outcome.patch else ArtifactState.NO_CHANGES
            outcome.patch_error = None


def _policy(spec: RunSpec, box: SandboxWorkspace, factory: PolicyFactory | None) -> PermissionPolicy:
    guard = None if spec.development else make_no_test_edit_guard(box)
    if factory is not None:
        return factory(guard)
    if spec.auto_approve_pytest:
        tools = {"run_pytest"}
        if spec.allow_commands:
            tools.add("run_command")
        return AutoApprovePolicy(write_guard=guard, allowed_high_risk_tools=frozenset(tools))
    if spec.source != "cli":
        return AutoApprovePolicy(write_guard=guard, allowed_high_risk_tools=frozenset())
    return InteractivePermissionPolicy(write_guard=guard)


@asynccontextmanager
async def open_run(
    spec: RunSpec, *, llm_factory: LLMFactory | None = None,
    on_event: TraceEventCallback | None = None,
    on_sandbox_created: Callable[[Path], None] | None = None,
    policy_factory: PolicyFactory | None = None,
) -> AsyncIterator[RunSession]:
    """共享沙盒和验收器，按打开的逆序释放部分初始化或中途取消的资源。"""
    cfg = spec.config
    with SandboxWorkspace(spec.repo, mode=cfg.sandbox_mode.value, docker_image=cfg.docker_image) as box:
        box.freeze_baseline(development=spec.development)
        if on_sandbox_created is not None:
            on_sandbox_created(box.root)
        policy = _policy(spec, box, policy_factory)
        verifier = PytestCompletionVerifier(box, timeout_sec=cfg.tool_timeout_sec, development=spec.development)
        registry = create_builtin_registry(box, default_timeout_sec=cfg.tool_timeout_sec, edit_feedback=cfg.edit_feedback)
        if spec.development:
            register_development(registry, box, cfg.tool_timeout_sec)
        plan = PlanState() if cfg.enable_plan_tool else None
        if plan is not None:
            registry.register(create_plan_tool(plan))
        memory = None
        if cfg.enable_memory:
            manager = LightweightMemoryManager(
                memory_file=spec.memory_path, max_rules_chars=cfg.max_project_rules_chars,
                top_k=cfg.max_memory_lessons, tag_pairs=cfg.memory_tag_pairs,
                max_lessons_chars=cfg.max_memory_lessons_chars,
                conflict_policy=ConflictPolicy(cfg.memory_conflict_policy),
            )
            memory = manager.load_for_task(repo_root=box.root, task=spec.task, repo_label=spec.repo_label)
        async with AsyncExitStack() as resources:
            if spec.use_mcp:
                client = await resources.enter_async_context(
                    StdioMCPClient.for_readonly_sandbox(box.root, call_timeout_sec=cfg.tool_timeout_sec)
                )
                await client.register_into(registry, replace=True)
            session = RunSession(
                spec=spec, sandbox=box, verifier=verifier, registry=registry, policy=policy,
                plan_state=plan, memory_bundle=memory, _resources=resources,
                _llm_factory=llm_factory or OpenAICompatibleLLMClient, _on_event=on_event,
            )
            try:
                yield session
            except asyncio.CancelledError:
                session.outcome.control = ControlState.CANCELLED
                raise
            except Exception:
                session.outcome.control = ControlState.ERROR
                raise
            finally:
                if session.outcome.control == ControlState.RUNNING:
                    session.outcome.control = ControlState.INTERRUPTED
                session._closed = True

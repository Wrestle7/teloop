"""共享装配与资源所有权。公开检查和评测方的隐藏终验使用同一候选版本。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
import subprocess
from typing import TYPE_CHECKING, Any

from agent_harness.config import AgentConfig
from agent_harness.loop import (
    AgentLoop, LLMClient, OpenAICompatibleLLMClient, PytestCompletionVerifier, make_no_test_edit_guard,
)
from agent_harness.loop.checkpoint import Checkpoint, NeedsReconciliation, SnapshotV2, load_snapshot
from agent_harness.memory import ConflictPolicy, FailureLesson, LightweightMemoryManager, MemoryBundle
from agent_harness.plan import PlanState, create_plan_tool
from agent_harness.runtime.delivery import (
    DeliveryConflict, PublishedDelivery, RegisterDelivery, check_output_paths, publish_delivery,
)
from agent_harness.runtime.spec import RunSpec
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import Candidate, CandidateDrift, freeze_candidate
from agent_harness.sandbox.patch import FrozenDelivery, freeze_delivery
from agent_harness.schemas import RunSummary, StopReason
from agent_harness.tools import (
    AutoApprovePolicy, InteractivePermissionPolicy, PermissionPolicy,
    ToolRegistry, WriteGuardFn, create_builtin_registry,
)
from agent_harness.tools.development import register_development
from agent_harness.tools.mcp_catalog import attach_server
from agent_harness.trace import TraceEventCallback

if TYPE_CHECKING:
    from agent_harness.runtime.budget import ModelRequestPool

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

    @classmethod
    def from_delivery(cls, delivery: FrozenDelivery) -> Verification:
        """托管正常结束、脱机恢复均以同一冻结结果及原因构造公开判定。"""
        return cls(
            revision=delivery.revision, public=_checked(delivery.public, delivery.verification_reason),
            requirements=dict(delivery.requirements), reason=delivery.verification_reason,
        )


@dataclass(slots=True)
class RunOutcome:
    """控制状态、模型停止、验证与交付互不覆盖。异常和取消时允许尚无摘要。"""

    control: ControlState = ControlState.RUNNING
    summary: RunSummary | None = None
    verification: Verification = field(default_factory=Verification)
    artifact: ArtifactState = ArtifactState.NO_CHANGES
    patch: Path | None = None
    patch_error: str | None = None
    published: PublishedDelivery | None = None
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
    delivery: FrozenDelivery | None = field(default=None, repr=False)
    outcome: RunOutcome = field(default_factory=RunOutcome)
    _resources: AsyncExitStack = field(repr=False)
    _llm_factory: LLMFactory = field(repr=False)
    _on_event: TraceEventCallback | None = field(repr=False)
    _request_pool: ModelRequestPool | None = field(default=None, repr=False)
    _retry_request: str | tuple[str, ...] | list[str] | None = field(default=None, repr=False)
    _on_control_persisted: Callable[[int], None] | None = field(default=None, repr=False)
    _checkpoint_init: Callable[[Checkpoint], None] | None = field(default=None, repr=False)
    _register_delivery: RegisterDelivery | None = field(default=None, repr=False)
    _mcp: tuple[dict, ...] = field(default=(), repr=False)
    _closed: bool = False

    def effective_config(self, *, binding: bool = False) -> dict[str, Any]:
        tools = {item.name: item.permission_level.value for item in self.registry.list_specs()}
        config = {
            **self.spec.public_config(), "binding_digest": self.spec.binding_digest,
            "tools": sorted(tools), "permissions": tools, "policy": type(self.policy).__name__,
        }
        # 旧内置桥的参数模式已由 checkpoint.start 的工具清单绑定，保留既有指纹。
        if self._mcp and (not binding or self.spec.mcp_servers):
            config["mcp_loaded"] = list(self._mcp)
        if not binding:
            cfg = self.spec.config
            config["enable_lessons"] = cfg.enable_memory and cfg.enable_lessons
            config["model_source"] = cfg.active_profile.model_source
            config["price_source"] = cfg.active_profile.price_source if cfg.pricing_mode != "unknown" else "unknown"
        return config

    async def run(self) -> RunOutcome:
        if self._closed or self.loop is not None or self.outcome.control != ControlState.RUNNING:
            raise RuntimeError("运行会话已结束或已启动")
        checkpoint = None
        if self.spec.checkpoint_path is not None:
            check_output_paths(self.spec.checkpoint_path, self.spec.out_patch)
            checkpoint = Checkpoint(
                self.spec.checkpoint_path, self.sandbox, resume=self.spec.resume,
                binding_context=self.effective_config(binding=True), on_control_persisted=self._on_control_persisted,
            )
            if self._checkpoint_init:
                self._checkpoint_init(checkpoint)
        with checkpoint.lock if checkpoint else nullcontext():
            return await self._run_locked(checkpoint)

    async def _run_locked(self, checkpoint: Checkpoint | None) -> RunOutcome:
        out = self.outcome
        try:
            try:
                # 延迟到真正执行时才创建客户端，离线配置检查不需要 API Key。
                llm = self._llm_factory(self.spec.config)
                close = getattr(llm, "aclose", None)
                if callable(close):
                    self._resources.push_async_callback(close)
                self.loop = AgentLoop(
                    config=self.spec.config, llm=llm, registry=self.registry, permission_policy=self.policy,
                    verifier=self.verifier, plan_state=self.plan_state, memory_bundle=self.memory_bundle,
                    on_event=self._on_event, checkpoint=checkpoint, runtime_config=self.effective_config,
                    verify_at_limit=self.spec.source == "managed",
                    request_pool=self._request_pool, retry_request=self._retry_request,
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
                if out.stop_reason != StopReason.ERROR:
                    delivery = freeze_delivery(
                        candidate, run_id=out.summary.run_id, stop_reason=out.summary.stop_reason.value,
                        closeout=state,
                    )
                    if checkpoint:
                        saved = load_snapshot(checkpoint.path)
                        if not isinstance(saved, SnapshotV2) or saved.delivery != delivery:
                            raise ValueError("终态检查点与当前交付不一致")
                    self.delivery = delivery
                if candidate.changes:
                    out.artifact = ArtifactState.PENDING if self.delivery else ArtifactState.FAILED
                    if not self.delivery:
                        out.patch_error = "异常停止，没有可发布的终态"
            if state is not None:
                out.record_verification(public=state.final_public, hidden=None, reason=state.final_reason or "")
            if self.spec.source == "eval":
                out.verification.hidden = CheckState.NOT_RUN
            if self.spec.source == "managed" or (self.spec.source == "cli" and (
                self.spec.out_patch is not None or self.spec.show_diff or self.spec.development
            )):
                await self.export(out)
            out.control = ControlState.ERROR if out.stop_reason == StopReason.ERROR else ControlState.FINISHED
            return out
        except asyncio.CancelledError:
            out.control = ControlState.CANCELLED
            raise
        except NeedsReconciliation:
            out.control = ControlState.NEEDS_RECONCILIATION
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
        if outcome.stop_reason == StopReason.ERROR:
            return
        candidate = self.candidate
        delivery = self.delivery
        if (candidate is None or candidate.digest != outcome.candidate_digest or delivery is None
                or delivery.candidate_digest != candidate.digest):
            raise RuntimeError("当前交付对象与运行结束时的候选版本不一致")
        trace = self.spec.config.trace_dir
        store = (self.spec.checkpoint_path.parent if self.spec.checkpoint_path else trace) / "deliveries"
        destination = self.spec.out_patch
        if self.spec.source != "managed" and destination is None:
            destination = trace / "patches" / f"{outcome.summary.run_id}.patch"
        try:
            work = asyncio.create_task(asyncio.to_thread(
                publish_delivery, delivery, store, out_patch=destination, register=self._register_delivery,
            ))
            try:
                outcome.published = await asyncio.shield(work)
            except asyncio.CancelledError:
                # 同步文件操作无法强行取消，保持根锁直到发布线程退出。
                await asyncio.gather(work, return_exceptions=True)
                raise
            if outcome.published is not None:
                outcome.patch = destination or outcome.published.patch
        except DeliveryConflict as exc:
            outcome.artifact = ArtifactState.CONFLICT
            outcome.patch_error = str(exc)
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
    request_pool: ModelRequestPool | None = None,
    retry_request: str | tuple[str, ...] | list[str] | None = None,
    on_control_persisted: Callable[[int], None] | None = None,
    checkpoint_init: Callable[[Checkpoint], None] | None = None,
    register_delivery: RegisterDelivery | None = None,
    work_parent: Path | None = None,
    managed_lessons: tuple[FailureLesson, ...] | None = None,
) -> AsyncIterator[RunSession]:
    """共享沙盒和验收器，按打开的逆序释放部分初始化或中途取消的资源。"""
    if retry_request is not None and not spec.resume:
        raise ValueError("仅续跑时可显式核对未知请求")
    cfg = spec.config
    with SandboxWorkspace(
        spec.repo, mode=cfg.sandbox_mode.value, docker_image=cfg.docker_image, work_parent=work_parent,
    ) as box:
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
            memory = manager.load_for_task(
                repo_root=box.root, task=spec.task, repo_label=spec.repo_label,
                lessons=managed_lessons if cfg.enable_lessons else (),
            )
        async with AsyncExitStack() as resources:
            reports = []
            servers = ((None,) if spec.use_mcp else ()) + spec.mcp_servers
            for server in servers:
                report = await attach_server(resources, server, box, registry, cfg.tool_timeout_sec)
                if not report["available"]:
                    raise ValueError("MCP 服务没有可加载的已授权工具")
                reports.append(report)
            session = RunSession(
                spec=spec, sandbox=box, verifier=verifier, registry=registry, policy=policy,
                plan_state=plan, memory_bundle=memory, _resources=resources,
                _llm_factory=llm_factory or OpenAICompatibleLLMClient, _on_event=on_event,
                _request_pool=request_pool, _retry_request=retry_request,
                _on_control_persisted=on_control_persisted, _checkpoint_init=checkpoint_init,
                _register_delivery=register_delivery, _mcp=tuple(reports),
            )
            try:
                yield session
            except asyncio.CancelledError:
                session.outcome.control = ControlState.CANCELLED
                raise
            except NeedsReconciliation:
                session.outcome.control = ControlState.NEEDS_RECONCILIATION
                raise
            except Exception:
                session.outcome.control = ControlState.ERROR
                raise
            finally:
                if session.outcome.control == ControlState.RUNNING:
                    session.outcome.control = ControlState.INTERRUPTED
                session._closed = True

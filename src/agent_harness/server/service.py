"""托管任务的生存期独立于 HTTP 连接。根锁保护文件，代次与状态版本保护数据库。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import asdict, dataclass
from hashlib import sha256
import logging
from math import isfinite
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from filelock import FileLock, Timeout

from agent_harness.capabilities import registered_models
from agent_harness.config import AgentConfig
from agent_harness.loop.checkpoint import (
    Checkpoint, NeedsReconciliation, SnapshotV2, checkpoint_lock, load_snapshot,
)
from agent_harness.runtime import RunOutcome, RunSpec, open_run, validated_config
from agent_harness.runtime.budget import ModelRequestPool
from agent_harness.runtime.delivery import publish_delivery
from agent_harness.runtime.executor import LLMFactory, Verification
from agent_harness.runtime.spec import COLLABORATION_FIELDS
from agent_harness.sandbox import check_docker_available
from agent_harness.sandbox.candidate import tree_hashes
from agent_harness.sandbox.patch import manifest_digest, private_storage_path
from agent_harness.server.approvals import ManagedPermissionPolicy
from agent_harness.server.lessons import managed_lessons
from agent_harness.server.managed_store import ACTIVE, StoreError
from agent_harness.server.scratch import AttemptScratch
from agent_harness.server.storage import SQLiteRunStore
from agent_harness.tools.permissions import PYTEST_SCOPES

if TYPE_CHECKING:
    from agent_harness.tools.mcp_catalog import MCPServer


log = logging.getLogger(__name__)


def repo_identity(path: Path) -> str:
    root = path.resolve(strict=True)
    st = root.stat()
    return manifest_digest({"path": str(root), "device": st.st_dev, "inode": st.st_ino})


def _scopes(request: dict) -> frozenset[str]:
    scopes = frozenset(request.get("pytest_scopes", ()))
    if not scopes <= PYTEST_SCOPES:
        raise StoreError(422, "包含未登记的测试目的")
    return scopes | ({"self_test"} if request.get("auto_approve_pytest") else set())


def _operation(snapshot: SnapshotV2) -> dict | None:
    records = snapshot.ledger.get("records", ())
    retried = {item.get("retry_of") for item in records if item.get("sent")}
    unknown = [item["request_id"] for item in records
               if item["phase"] in {"sent", "unknown"} and item["request_id"] not in retried]
    action = snapshot.in_flight
    if not (unknown or action):
        return None
    if action:
        kind = ("test" if action.startswith(("run_pytest:", "verification:"))
                else "command" if action.startswith("run_command:") else "external")
    else:
        kind = "model"
    identity = manifest_digest({"root": snapshot.root_run_id, "sequence": snapshot.sequence,
                                "action": action, "unknown": unknown})
    return {"id": identity, "kind": kind, "retry_request": unknown if kind == "model" else [],
            "reason": "request_unknown" if kind == "model" else "execution_unconfirmed"}


@dataclass(slots=True)
class _Job:
    row: dict
    spec: RunSpec
    lock: FileLock
    worker: asyncio.Task | None = None
    runner: asyncio.Task | None = None
    stopping: bool = False
    cancelling: bool = False

    def stop(self, *, shutdown: bool = False) -> None:
        self.stopping |= shutdown
        self.cancelling |= not shutdown
        if self.runner and not self.runner.done() and not self.runner.cancelling():
            self.runner.cancel()

    def check_cancel(self) -> None:
        if self.stopping or self.cancelling:
            raise asyncio.CancelledError()


class ManagedRunService:
    def __init__(
        self, store: SQLiteRunStore, *, base_config: AgentConfig, repos: dict[str, Path], root: Path,
        max_active: int = 4, approval_timeout_sec: float = 300, request_pool: ModelRequestPool | None = None,
        llm_factory: LLMFactory | None = None, on_sandbox_created: Callable[[Path], None] | None = None,
        allowed_models: Mapping[str, Sequence[str]] | None = None, mcp_servers: tuple[MCPServer, ...] = (),
    ):
        if max_active < 1 or not isfinite(approval_timeout_sec) or approval_timeout_sec <= 0:
            raise ValueError("任务容量和等待审批时限必须为正数")
        self.store, self.root = store, root.resolve()
        self.base_config = validated_config(base_config)
        self.models = registered_models(self.base_config, allowed_models)
        self.mcp_servers = tuple(mcp_servers)
        self.repos = {label: path.resolve() for label, path in repos.items()}
        self.max_active, self.approval_timeout_sec = max_active, float(approval_timeout_sec)
        self.request_pool = request_pool or ModelRequestPool()
        self.llm_factory, self.on_sandbox_created = llm_factory, on_sandbox_created
        self._jobs: dict[str, _Job] = {}
        self._commands: set[asyncio.Task] = set()
        self._open = False

    def _folder(self, root_id: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", root_id):
            raise StoreError(404, "任务不存在")
        folder = self.root / root_id
        if folder.resolve() != folder:
            raise StoreError(409, "任务存储位置异常")
        return folder

    def checkpoint_path(self, root_run_id: str) -> Path:
        return self._folder(root_run_id) / "checkpoint.json"

    def trace_dir(self, root_run_id: str) -> Path:
        return self._folder(root_run_id) / "traces"

    def _acquire(self, root_id: str) -> FileLock:
        path = self.checkpoint_path(root_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if any(p.is_symlink() or (p.exists() and (not p.is_file() or p.stat().st_nlink != 1))
               for p in (path, path.with_name(path.name + ".lock"))):
            raise StoreError(409, "检查点路径异常")
        lock = checkpoint_lock(path)
        try:
            lock.acquire(timeout=0)
        except Timeout as exc:
            raise StoreError(409, "根任务仍有活动执行者") from exc
        return lock

    async def start(self) -> None:
        if self._open:
            return
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for row in await self.store.active_attempts():
            try:
                lock = self._acquire(row["root_run_id"])
            except StoreError:
                # 另一进程仍持有根锁。心跳不决定抢占权。
                continue
            try:
                current = await self.store.get_attempt(row["owner_id"], row["run_id"])
                if current["latest"] and current["status"] in ACTIVE:
                    await self._recover(current)
            finally:
                lock.release()
        self._open = True

    async def shutdown(self) -> None:
        self._open = False
        if self._commands:
            await asyncio.gather(*tuple(self._commands), return_exceptions=True)
        active = list(self._jobs.values())
        for job in active:
            job.stop(shutdown=True)
        await asyncio.gather(*(job.worker for job in active if job.worker), return_exceptions=True)

    async def _accept(self, command: Coroutine[Any, Any, dict]) -> dict:
        if not self._open:
            command.close()
            raise StoreError(503, "任务服务尚未就绪")
        # 接单与获得任务所有权之间，客户端取消不能留下无人执行的已受理记录。
        task = asyncio.create_task(command)
        self._commands.add(task)
        task.add_done_callback(self._commands.discard)
        return await asyncio.shield(task)

    async def _spec(self, request: dict, run_id: str, root_id: str, *, resume: bool) -> tuple[RunSpec, str]:
        alias = request["repo_alias"]
        repo = self.repos.get(alias)
        if repo is None or not repo.is_dir() or repo.resolve() != repo:
            raise StoreError(403, "仓库别名不可用")
        if not private_storage_path(self.root, repo):
            raise StoreError(403, "服务存储位置与登记仓库重叠")
        identity = repo_identity(repo)
        if resume and request.get("_repo_identity") != identity:
            raise StoreError(409, "仓库别名的实际目标已经改变")
        request["_repo_identity"] = identity
        base = self.base_config
        fields = {"provider": "provider", "max_steps": "max_steps", "max_requests": "max_requests",
                  "sandbox_mode": "sandbox_mode", "max_cost_usd": "max_cost_usd",
                  "max_output_tokens": "max_output_tokens", "enable_masking": "enable_observation_masking",
                  "enable_plan": "enable_plan_tool", "enable_memory": "enable_memory",
                  "enable_lessons": "enable_lessons", "closeout": "closeout"}
        overrides = {name: request[key] for key, name in fields.items() if request.get(key) is not None}
        overrides.update({name: request[name] for name in COLLABORATION_FIELDS if request.get(name) is not None})
        if overrides.get("explore_evidence"):
            overrides["explore"] = True
        if base.closeout.requirements and "closeout" in overrides:
            closeout = dict(overrides["closeout"])
            if not closeout.get("requirements"):
                closeout.update(coverage=True, requirements=base.closeout.requirements)
                overrides["closeout"] = closeout
        overrides["trace_dir"] = self.trace_dir(root_id)
        try:
            config = validated_config(base, overrides)
            selected = request.get("model") or config.model
            if selected not in self.models.get(config.provider.value, ()):
                raise StoreError(409 if resume else 422, "模型未在指定提供方下登记")
            config = config.with_model(request.get("model"), source="request")
            external = ()
            if request.get("mcp_servers"):
                from agent_harness.tools.mcp_catalog import resolve_mcp_servers

                external = resolve_mcp_servers(self.mcp_servers, request["mcp_servers"])
            if (config.max_steps > base.max_steps or config.max_cost_usd > base.max_cost_usd
                    or config.request_limit > base.request_limit
                    or base.max_output_tokens and config.max_output_tokens > base.max_output_tokens
                    or base.sandbox_mode.value == "docker" and config.sandbox_mode.value != "docker"):
                raise StoreError(422, "运行请求超出服务允许范围")
            if not config.has_api_key and self.llm_factory is None:
                raise StoreError(422, "当前模型没有可用凭据")
            if config.sandbox_mode.value == "docker":
                available = await asyncio.to_thread(check_docker_available, config.docker_image)
                if not available.ready:
                    raise StoreError(422, "Docker 环境或指定镜像不可用")
            spec = RunSpec.create(
                source="managed", repo=repo, repo_label=alias, task=request["task"], config=config,
                run_id=run_id, checkpoint_path=self.checkpoint_path(root_id), resume=resume,
                development=request.get("mode") == "dev", use_mcp=request.get("use_mcp", False),
                mcp_servers=external,
                auto_approve_pytest=request.get("auto_approve_pytest", False),
                allow_commands=request.get("allow_commands", False),
            )
        except ValueError as exc:
            raise StoreError(409 if resume else 422, "运行配置、MCP 服务或授权组合无效") from exc
        memory = None
        # 旧任务读取过本机 JSONL，仍检查其原绑定。新托管任务只接收所有者审核的数据库快照。
        legacy_memory = resume and "enable_lessons" not in request.get("_effective", {})
        if legacy_memory and config.enable_memory and config.enable_lessons and spec.memory_path.is_file():
            memory = sha256(await asyncio.to_thread(spec.memory_path.read_bytes)).hexdigest()
        digest = manifest_digest({"binding": spec.binding_digest, "identity": identity, "memory": memory,
                                  "scopes": sorted(_scopes(request)), "approval_timeout": self.approval_timeout_sec})
        return spec, digest

    async def create(self, owner_id: str, request: dict, *, key: str) -> dict:
        return await self._accept(self._create(owner_id, dict(request), key))

    async def _create(self, owner_id: str, request: dict, key: str) -> dict:
        # 老客户端省略关闭项，新客户端可能逐项传 false。显式覆盖已开启的服务默认值仍须绑定。
        canonical = {k: v for k, v in request.items()
                     if k not in COLLABORATION_FIELDS or v is not False or getattr(self.base_config, k)}
        fingerprint = manifest_digest({"action": "create", "request": canonical})
        previous = await self.store.lookup(owner_id, key, fingerprint)
        if previous:
            return previous
        run_id = uuid4().hex
        spec, digest = await self._spec(request, run_id, run_id, resume=False)
        request["_effective"] = {
            **spec.public_config(), "pytest_scopes": sorted(_scopes(request)),
            "max_requests": spec.config.request_limit, "approval_timeout_sec": self.approval_timeout_sec,
            "model_source": spec.config.active_profile.model_source,
            "price_source": (spec.config.active_profile.price_source
                             if spec.config.pricing_mode != "unknown" else "unknown"),
            "enable_lessons": spec.config.enable_memory and spec.config.enable_lessons,
        }
        lock = self._acquire(run_id)
        try:
            row, created = await self.store.create_attempt(
                owner_id, run_id, key=key, fingerprint=fingerprint, request=request,
                config_digest=digest, max_active=self.max_active,
            )
            if created:
                self._launch(_Job(row, spec, lock))
                lock = None
            return row
        finally:
            if lock:
                lock.release()

    async def resume(self, owner_id: str, run_id: str, *, state_version: int, key: str | None = None) -> dict:
        return await self._accept(self._resume(owner_id, run_id, state_version, key))

    async def _resume(self, owner_id: str, run_id: str, version: int, key: str | None) -> dict:
        fingerprint = manifest_digest({"action": "resume", "run_id": run_id, "state_version": version})
        if key:
            prior = await self.store.lookup(owner_id, key, fingerprint)
            if prior:
                return prior
        parent = await self.store.get_attempt(owner_id, run_id)
        root_id = parent["root_run_id"]
        try:
            lock = self._acquire(root_id)
        except StoreError:
            if key:
                prior = await self.store.lookup(owner_id, key, fingerprint)
                if prior:
                    return prior
            raise
        try:
            parent = await self.store.get_attempt(owner_id, run_id)
            if (not parent["latest"] or parent["state_version"] != version
                    or parent["status"] != "interrupted" or parent["cancel_requested"]):
                raise StoreError(409, "当前任务状态不允许续跑")
            snap = self._snapshot(parent)
            if not snap or snap.state == "finished":
                raise StoreError(409, "没有可恢复的执行检查点")
            decision = parent.get("operation") or {}
            op = _operation(snap)
            if op and (op["id"] != decision.get("id") or decision.get("decision") not in {"retry", "discard"}):
                raise StoreError(409, "请先核对结果不明的操作")
            child_id = uuid4().hex
            spec, digest = await self._spec(parent["request"], child_id, root_id, resume=True)
            files = await asyncio.to_thread(tree_hashes, spec.repo, source=True)
            if digest != parent["config_digest"] or manifest_digest(files) != snap.baseline_digest:
                raise StoreError(409, "仓库、模型、记忆或运行策略发生变化")
            if "enable_lessons" in parent["request"].get("_effective", {}):
                await managed_lessons(self.store, parent, spec)
            await self._sync(parent, snap)
            row = await self.store.resume_attempt(
                owner_id, run_id, child_id, state_version=version, max_active=self.max_active,
                key=key, fingerprint=fingerprint if key else None,
            )
            if not row.get("replayed"):
                self._launch(_Job(row, spec, lock))
                lock = None
            return row
        finally:
            if lock:
                lock.release()

    async def cancel(self, owner_id: str, run_id: str, *, state_version: int | None = None) -> dict:
        row = await self.store.cancel(owner_id, run_id, state_version=state_version)
        if row["status"] == "cancelling" and (job := self._jobs.get(run_id)):
            job.stop()
        return row

    async def decide(self, owner_id: str, run_id: str, approval_id: str, *,
                     generation: int, state_version: int, allow: bool) -> dict:
        return await self.store.decide_approval(owner_id, run_id, approval_id, generation=generation,
                                                state_version=state_version, allow=allow)

    async def resolve(self, owner_id: str, run_id: str, op_id: str, *,
                      generation: int, state_version: int, action: str) -> dict:
        row = await self.store.get_attempt(owner_id, run_id)
        lock = self._acquire(row["root_run_id"])
        try:
            if action != "terminate":
                snap = self._snapshot(row)
                op = _operation(snap) if snap else None
                if op is None or op["id"] != op_id:
                    raise StoreError(409, "核对动作与当前快照不一致")
            return await self.store.resolve(owner_id, run_id, op_id, generation=generation,
                                            state_version=state_version, decision=action)
        finally:
            lock.release()

    def _launch(self, job: _Job) -> None:
        run_id = job.row["run_id"]
        self._jobs[run_id] = job
        job.worker = asyncio.create_task(self._work(job), name=f"managed-{run_id}")

    def _snapshot(self, row: dict) -> SnapshotV2 | None:
        path = self.checkpoint_path(row["root_run_id"])
        if not path.exists():
            return None
        try:
            state = load_snapshot(path)
        except (OSError, ValueError) as exc:
            raise StoreError(409, "检查点不完整或校验失败") from exc
        if (not isinstance(state, SnapshotV2) or state.root_run_id != row["root_run_id"]
                or state.task != row["request"]["task"] or state.sequence < row["checkpoint_seq"]):
            raise StoreError(409, "检查点与任务的归属或进度不一致")
        return state

    async def _sync(self, row: dict, snapshot: SnapshotV2 | None) -> None:
        if snapshot and snapshot.run_id == row["run_id"] and snapshot.sequence > row["checkpoint_seq"]:
            await self.store.sync_checkpoint(row["run_id"], row["generation"], snapshot)
            row["checkpoint_seq"] = snapshot.sequence

    async def _execute(self, job: _Job, notify: Callable) -> RunOutcome:
        row, spec = job.row, job.spec
        run_id, generation = row["run_id"], row["generation"]
        decision = row.get("operation") or {}
        if decision.get("seq", 0) <= row["control_seq"]:
            decision = {}
        retry = decision.get("retry_request") if decision.get("decision") == "retry" else None

        def event(item):
            if item.event_type == "request_sent":
                job.check_cancel()
                self.store.claim_action(run_id, generation, approval_id=None, digest="")
            notify(item)

        def policy_factory(guard):
            return ManagedPermissionPolicy(
                self.store, row, scopes=_scopes(row["request"]), commands=spec.allow_commands,
                timeout=self.approval_timeout_sec, write_guard=guard, check_cancel=job.check_cancel,
            )

        def bind(cp: Checkpoint):
            cp.lock = job.lock
            session.policy.attach(cp)
            if decision.get("decision") in {"discard", "retry"}:
                snap = self._snapshot(row)
                if not snap or (_operation(snap) or {}).get("id") != decision["id"]:
                    raise StoreError(409, "待核对操作发生变化")
                cp.resolution_seq = decision["seq"]
                if retry:
                    cp.retry_ids = frozenset(retry)
                else:
                    cp.discard_in_flight = snap.in_flight

        def confirm(seq: int):
            self.store.confirm_control(run_id, generation, seq)

        job.check_cancel()
        lessons = (await managed_lessons(self.store, row, spec)
                   if "enable_lessons" in row["request"].get("_effective", {}) else None)
        job.check_cancel()
        workspace = AttemptScratch(self._folder(row["root_run_id"]), row).create()
        async with open_run(
            spec, llm_factory=self.llm_factory, on_event=event, policy_factory=policy_factory,
            checkpoint_init=bind, on_control_persisted=confirm, on_sandbox_created=self.on_sandbox_created,
            request_pool=self.request_pool, retry_request=retry, work_parent=workspace,
            managed_lessons=lessons,
        ) as session:
            job.check_cancel()
            return await session.run()

    async def _work(self, job: _Job) -> None:
        row = job.row
        run_id, generation = row["run_id"], row["generation"]
        try:
            from agent_harness.server.projection import TraceProjector

            projector = TraceProjector(self.store, run_id, generation, self.trace_dir(row["root_run_id"]))
            projector.start()
            error = None
            outcome = None
            try:
                active = await self.store.heartbeat(run_id, generation)
                if active["cancel_requested"]:
                    job.stop()
                job.check_cancel()
                job.runner = asyncio.create_task(self._execute(job, projector.notify), name=f"execute-{run_id}")
                while not job.runner.done():
                    done, _ = await asyncio.wait([job.runner], timeout=0.25)
                    if done:
                        break
                    active = await self.store.heartbeat(run_id, generation)
                    if active["cancel_requested"]:
                        job.stop()
                    await self._sync(row, self._snapshot(row))
                outcome = await job.runner
            except (Exception, asyncio.CancelledError) as exc:
                error = exc
            finally:
                if job.runner and not job.runner.done():
                    job.stop(shutdown=True)
                    await asyncio.gather(job.runner, return_exceptions=True)
                try:
                    await projector.close()
                finally:
                    await asyncio.to_thread(AttemptScratch(self._folder(row["root_run_id"]), row).reap)
            await self._finish(row, outcome=outcome, error=error, shutdown=job.stopping)
        except Exception as exc:
            await self._record_failure(row, exc)
        finally:
            self._jobs.pop(run_id, None)
            job.lock.release()

    async def _record_failure(self, row: dict, error: BaseException) -> None:
        try:
            current = await self.store.get_attempt(row["owner_id"], row["run_id"])
            if current["latest"] and current["status"] in ACTIVE:
                status = "cancelled" if current["cancel_requested"] and isinstance(error, StoreError) else "error"
                await self.store.transition(row["run_id"], row["generation"], status,
                                            reason=type(error).__name__)
        except Exception as exc:
            # 数据库暂不可写时保留快照，下一次启动按根锁核对。日志仅记录错误类别。
            log.error("托管任务状态暂无法登记 %s %s", row["run_id"], type(exc).__name__)

    async def _recover(self, row: dict) -> None:
        from agent_harness.server.projection import TraceProjector

        try:
            await asyncio.to_thread(AttemptScratch(self._folder(row["root_run_id"]), row).reap)
            await TraceProjector(self.store, row["run_id"], row["generation"],
                                 self.trace_dir(row["root_run_id"])).close()
            await self._finish(row, shutdown=True)
        except Exception as exc:
            await self._record_failure(row, exc)

    async def _finish(self, row: dict, *, outcome: RunOutcome | None = None,
                      error: BaseException | None = None, shutdown: bool = False) -> None:
        run_id, generation = row["run_id"], row["generation"]
        snapshot = self._snapshot(row)
        await self._sync(row, snapshot)
        current = await self.store.get_attempt(row["owner_id"], run_id)
        if not current["latest"] or current["generation"] != generation:
            return
        state = snapshot.cursor.closeout if snapshot else None
        summary = {"budget": snapshot.budget.model_dump(mode="json")} if snapshot else {}
        if snapshot and snapshot.cursor.limit_reason:
            summary["limit_reason"] = snapshot.cursor.limit_reason
        if state:
            summary.update(accepted=state.accepted, acceptance_reason=state.acceptance_reason)
        if current["cancel_requested"]:
            failed = error and not isinstance(error, (asyncio.CancelledError, StoreError, NeedsReconciliation))
            await self.store.transition(run_id, generation, "error" if failed else "cancelled",
                                        summary=summary, reason=type(error).__name__ if failed else "cancelled")
            return
        if snapshot and snapshot.state == "finished":
            delivery = snapshot.delivery
            await self.store.transition(run_id, generation, "finalizing", state_version=current["state_version"])
            summary.update(candidate_digest=delivery.candidate_digest, baseline_digest=delivery.baseline_digest,
                           changes_digest=delivery.changes_digest, stop_reason=snapshot.stop,
                           tests_digest=delivery.tests_digest, environment_digest=delivery.environment_digest)
            summary["verification"] = asdict(Verification.from_delivery(delivery))
            receipt = outcome.published if outcome else None
            try:
                if receipt is None and delivery.files:
                    receipt = await asyncio.to_thread(
                        publish_delivery, delivery, self._folder(row["root_run_id"]) / "deliveries",
                    )
                if receipt:
                    from agent_harness.server.artifacts import register_delivery

                    await register_delivery(self.store, self.root, row, receipt)
                summary["artifact"] = "ready" if receipt else "no_changes"
            except (OSError, RuntimeError, ValueError):
                # 终验结论仍保留，后续可凭同一冻结字节显式补交付。
                summary["artifact"] = "failed"
            await self.store.transition(run_id, generation, "finished", summary=summary,
                                        stop_reason=snapshot.stop)
            return
        operation = _operation(snapshot) if snapshot else None
        if operation:
            await self.store.transition(run_id, generation, "needs_reconciliation", summary=summary,
                                        reason=operation["reason"], operation=operation)
        elif shutdown and snapshot:
            await self.store.transition(run_id, generation, "interrupted", summary=summary,
                                        reason="execution_interrupted")
        else:
            await self.store.transition(run_id, generation, "error", summary=summary,
                                        stop_reason=outcome.stop_reason if outcome else None,
                                        reason=type(error).__name__ if error else "execution_failed")

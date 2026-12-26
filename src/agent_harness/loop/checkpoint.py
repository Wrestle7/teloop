from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Literal

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_harness.closeout import CloseoutState
from agent_harness.config import AgentConfig
from agent_harness.loop.llm import LLMResponse
from agent_harness.loop.verifier import VerificationResult
from agent_harness.plan import PlanChangeSummary, PlanItem, PlanState
from agent_harness.sandbox.candidate import freeze_candidate, tree_hashes
from agent_harness.sandbox.patch import (
    FrozenDelivery, change_hashes, checked_path, freeze_delivery, manifest_digest, private_storage_path,
)
from agent_harness.sandbox.workspace import SandboxWorkspace
from agent_harness.schemas import BudgetState, LimitReason, LimitRecord, StopReason

ReadTarget = tuple[str, tuple[int, int] | None]


class NeedsReconciliation(ValueError):
    """已开始的外部操作没有可信结果。恢复前需要核对执行方的记录。"""


class ToolReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tool_call_id: str
    name: str
    ok: bool
    error_type: str | None
    exit_code: int | None


def tool_request_message(response: LLMResponse) -> dict[str, Any]:
    return {
        "role": "assistant", "content": response.content or None,
        "tool_calls": [{"id": call.id, "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments_raw}}
                       for call in response.tool_calls],
    }


class Cursor(LimitRecord):
    model_config = ConfigDict(extra="forbid")
    messages: list[dict[str, Any]]
    turns: list[tuple[str, ...]]
    reads: list[list[ReadTarget] | None]
    plan_only: int
    ranges: dict[str, list[tuple[int, int]]]
    redundant: dict[str, int]
    rejections: int
    failed_calls: set[str]
    edited: bool
    failures: list[tuple[tuple[str, str, str], int]]
    closeout: CloseoutState | None = None
    receipts: list[ToolReceipt] = Field(default_factory=list)
    turn_validation_error: bool = False
    guard_stop: str | None = None
    guard_answer: str = ""
    confirmed_public: dict[str, VerificationResult] = Field(default_factory=dict)
    reminder_sent: bool = False


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    version: Literal[1] = 1
    run_id: str
    task: str
    binding: str
    state: Literal["ready", "pending", "finished"]
    budget: BudgetState
    cursor: Cursor
    response: LLMResponse | None = None
    items: list[PlanItem] = Field(default_factory=list)
    history: list[PlanChangeSummary] = Field(default_factory=list)
    replan_reason: str | None = None
    files: dict[str, str]
    stop: str | None = None


class SnapshotV2(Snapshot):
    version: Literal[2] = 2
    root_run_id: str
    parent_run_id: str | None
    sequence: int = Field(ge=1)
    control_seq: int = Field(ge=0)
    upgraded_from: str | None = None
    tool_cursor: int = Field(ge=0)
    in_flight: str | None = None
    file_hashes: dict[str, dict[str, str | None]]
    baseline_digest: str
    ledger: dict[str, Any] = Field(default_factory=dict, repr=False)
    main_messages: list[dict[str, Any]] | None = Field(default=None, repr=False)
    delivery: FrozenDelivery | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def _validate_progress(self) -> SnapshotV2:
        if self.cursor.limit_reason is not None:
            stop = self.stop or self.cursor.guard_stop
            if (stop not in {StopReason.MAX_COST, StopReason.MAX_STEPS}
                    or stop == StopReason.MAX_STEPS and self.cursor.limit_reason != LimitReason.STEP_LIMIT
                    or self.cursor.guard_stop and self.cursor.guard_stop != stop):
                raise ValueError("限额明细与已记录的停止原因不一致")
        if (self.response is not None) != (self.state == "pending"):
            raise ValueError("检查点阶段与待处理响应不一致")
        if self.main_messages is not None and self.state != "ready":
            raise ValueError("已处理响应不能同时标记为待发送")
        if self.tool_cursor != len(self.cursor.receipts):
            raise ValueError("工具消费游标与结果数量不一致")
        if self.tool_cursor:
            self._validate_tools()
        if self.files.keys() != self.file_hashes.keys():
            raise ValueError("工作区文件与变更清单不一致")
        for name, content in self.files.items():
            info = self.file_hashes[name]
            if set(info) != {"before", "after"} or info["after"] != _sha(content.encode("utf8")):
                raise ValueError("工作区文件与保存摘要不一致")
        if self.state == "finished":
            if not self.stop or self.in_flight or self.delivery is None:
                raise ValueError("终态缺少冻结交付或仍有未完成动作")
            self._validate_delivery(self.delivery)
        elif self.stop or self.delivery:
            raise ValueError("检查点未结束，不能含终态信息")
        return self

    def _validate_tools(self) -> None:
        messages = self.cursor.messages
        if (not self.response or self.tool_cursor > len(self.response.tool_calls)
                or len(messages) <= self.tool_cursor):
            raise ValueError("工具游标超出待处理响应")
        request = messages[-self.tool_cursor - 1]
        if request != tool_request_message(self.response):
            raise ValueError("工具请求和待处理响应不匹配")
        for i, receipt in enumerate(self.cursor.receipts):
            call = self.response.tool_calls[i]
            message = messages[-self.tool_cursor + i]
            if (receipt.tool_call_id != call.id or receipt.name != call.name
                    or message.get("role") != "tool" or message.get("tool_call_id") != call.id
                    or not isinstance(message.get("content"), str)):
                raise ValueError("工具结果与已消费请求不匹配")

    def _validate_delivery(self, delivery: FrozenDelivery) -> None:
        closeout = self.cursor.closeout
        if (delivery.run_id != self.run_id or delivery.stop_reason != self.stop
                or delivery.baseline_digest != self.baseline_digest
                or change_hashes(delivery.changes()) != self.file_hashes
                or delivery.revision != (closeout.revision if closeout else 0)
                or delivery.public != (closeout.final_public if closeout else None)
                or delivery.verification_reason != ((closeout.final_reason or "") if closeout else "")
                or delivery.requirements != ({k: v.status for k, v in closeout.evidence.items()} if closeout else {})
                or (closeout and closeout.candidate_digest and closeout.candidate_digest != delivery.candidate_digest)):
            raise ValueError("冻结交付与终态检查点的版本或验收结果不符")


def _sha(payload: bytes) -> str:
    return sha256(payload).hexdigest()


def _decode(content: bytes) -> Snapshot:
    data = json.loads(content)
    if not isinstance(data, dict) or not isinstance(data.get("payload"), str):
        raise ValueError("检查点格式无效")
    raw = data["payload"].encode("utf8")
    if _sha(raw) != data.get("sha256"):
        raise ValueError("检查点校验失败")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("检查点载荷格式无效")
    if payload.get("version") == 2:
        return SnapshotV2.model_validate_json(raw)
    state = Snapshot.model_validate_json(raw)
    if (state.response is not None) != (state.state == "pending"):
        raise ValueError("检查点阶段与待处理响应不一致")
    return state


def checkpoint_lock(path: Path) -> FileLock:
    """V1 正本与同名 V2 升级副本共享主锁，竞争者立即返回。"""
    source = str(path.resolve()).removesuffix(".v2")
    return FileLock(source + ".lock", timeout=0)


def _upgrade_path(path: Path) -> Path:
    return path.with_name(path.name + ".v2")


def load_snapshot(path: Path, *, follow_upgrade: bool = True) -> Snapshot:
    original = path.read_bytes()
    state = _decode(original)
    if state.version == 1 and follow_upgrade and _upgrade_path(path).exists():
        newer = _decode(_upgrade_path(path).read_bytes())
        if not isinstance(newer, SnapshotV2) or newer.upgraded_from != _sha(original):
            raise ValueError("旁路检查点与原始 V1 文件不匹配")
        return newer
    return state


def _save(path: Path, state: Snapshot) -> str:
    content = state.model_dump_json()
    data = json.dumps(dict(sha256=_sha(content.encode("utf8")), payload=content),
                      ensure_ascii=False).encode("utf8")
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".checkpoint-", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(tmp, path)
            if os.name == "posix":
                fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            out.close()
            tmp.unlink(missing_ok=True)
    return _sha(data)


def _legacy_binding(config: AgentConfig, inputs: dict[str, Any]) -> str:
    """严格复用 V1 的配置投影和 JSON 编码。不能用新增字段推断旧运行的授权。"""
    if config.explore_team or config.review_diff:
        raise ValueError("V1 检查点没有双路调查或复核授权，不能在续跑时启用")
    settings = config.model_dump(mode="json", exclude={
        "profiles", "trace_dir", "max_requests", "assistant_max_output_tokens",
        "input_token_upper_bound", "main_cost_reserve_usd",
    })
    if config.max_output_tokens is None:
        settings.pop("max_output_tokens")
    if not config.closeout.enabled:
        settings.pop("closeout")
    elif not config.closeout.early_coverage:
        settings["closeout"].pop("early_coverage")
    return _sha(json.dumps({**inputs, "config": settings}, sort_keys=True).encode("utf8"))


def verify_legacy(snapshot: Snapshot, box: SandboxWorkspace, config: AgentConfig,
                  tools: list[dict[str, Any]], initial_messages: list[dict[str, Any]]) -> None:
    """补交付前仅比对 V1 的原配置和初始文件，不启动运行或写入原件。"""
    if snapshot.version != 1:
        raise ValueError("只能用旧指纹校验 V1 检查点")
    info = dict(root=str(box.source_repo.resolve()), model=config.model, messages=initial_messages,
                tools=tools, files=tree_hashes(box.root), sandbox=box.mode)
    if snapshot.binding != _legacy_binding(config, info):
        raise ValueError("仓库内容、任务或模型与工具配置发生变化，旧检查点无法核对")


class Checkpoint:
    """单写者持有根任务锁。只在快照成功发布后确认指令消费。"""

    def __init__(self, path: Path, box: SandboxWorkspace, *, resume: bool,
                 binding_context: dict[str, Any] | None = None,
                 on_control_persisted: Callable[[int], None] | None = None):
        self.path = path.resolve()
        if self.path.is_relative_to(box.root):
            raise ValueError("检查点不能位于模型的工作目录内")
        source = box.source_repo.resolve()
        if not private_storage_path(self.path, source):
            raise ValueError("检查点请放在源仓库之外或其 runs、.private、.agent_harness 子目录内")
        if self.path.is_dir():
            raise ValueError("检查点需要文件路径")
        self.box = box
        self.resume = resume
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = checkpoint_lock(self.path)
        self.binding_context = binding_context or {}
        self.on_control_persisted = on_control_persisted
        self.binding = ""
        self.root_run_id = ""
        self.parent_run_id: str | None = None
        self.sequence = 0
        self.control_seq = 0
        self._pending_seq = 0
        self._upgraded_from: str | None = None
        self._published: str | None = None
        self._finished = False
        self.baseline_digest = ""
        self.before_dispatch: Callable[[str], None] | None = None
        self.discard_in_flight: str | None = None
        self.resolution_seq = 0
        self.retry_ids: frozenset[str] = frozenset()

    def stage_control(self, seq: int) -> bool:
        """返回 False 时该序号已经处理或正在等待当前工具落盘。"""
        if not self.lock.is_locked or not self.binding or self._finished:
            raise RuntimeError("检查点未启动")
        if type(seq) is not int or seq < 1:
            raise ValueError("指令序号必须是正整数")
        if seq <= self._pending_seq:
            return False
        self._pending_seq = seq
        return True

    def start(self, task: str, config: AgentConfig, tools: list[dict[str, Any]],
              initial_messages: list[dict[str, Any]], plan: PlanState | None, *,
              policy: dict[str, Any] | None = None) -> Snapshot | None:
        if not self.lock.is_locked:
            raise RuntimeError("检查点未加锁")
        if not self.resume and self.path.exists():
            raise FileExistsError("检查点已存在，续跑请使用 --resume")
        if self.box.baseline is None:
            self.box.freeze_baseline(development=any(t["function"]["name"] == "create_file" for t in tools))
        files = tree_hashes(self.box.root)
        self.baseline_digest = manifest_digest(files)
        info = dict(root=str(self.box.source_repo.resolve()), model=config.model, messages=initial_messages,
                    tools=tools, files=files, sandbox=self.box.mode)
        self.binding = manifest_digest({
            **info, "task": task, "context": self.binding_context, "policy": policy,
            "config": config.model_dump(mode="json", exclude={"profiles", "trace_dir"}),
            "profile": config.active_profile.model_dump(mode="json", exclude={"api_key"}),
            "environment": freeze_candidate(self.box).environment_digest,
        })
        if not self.resume:
            return None
        state = load_snapshot(self.path)
        if state.state == "finished":
            raise ValueError(f"任务已经结束 {state.stop}，拒绝重复执行")
        expected = self.binding if state.version == 2 else _legacy_binding(config, info)
        if state.binding != expected or state.task != task:
            raise ValueError("仓库内容、任务或模型与工具配置发生变化，拒绝混用检查点")
        self.parent_run_id = state.run_id
        if isinstance(state, SnapshotV2):
            if state.baseline_digest != self.baseline_digest:
                raise ValueError("仓库基线与检查点不一致")
            self.root_run_id = state.root_run_id
            self.sequence = state.sequence
            self.control_seq = self._pending_seq = state.control_seq
            self._upgraded_from = state.upgraded_from
            if state.upgraded_from and not self.path.name.endswith(".v2"):
                self.path = _upgrade_path(self.path)
            self._published = _sha(self.path.read_bytes())
            if self.discard_in_flight is not None:
                if (state.in_flight != self.discard_in_flight
                        or not state.in_flight.startswith(("run_pytest:", "verification:"))):
                    raise NeedsReconciliation("待处置动作已经变化，拒绝复用旧决定")
                state = state.model_copy(update={"in_flight": None})
            for rel, item in state.file_hashes.items():
                if files.get(rel) != item["before"]:
                    raise ValueError("文件首次编辑前摘要与仓库不符")
        else:
            self.root_run_id = state.run_id
            self._upgraded_from = _sha(self.path.read_bytes())
            self.path = _upgrade_path(self.path)
            if self.path.exists():
                raise FileExistsError("拒绝覆盖已有 V2 升级文件")
        if plan is not None:
            plan.items = state.items
            plan.history = state.history
            plan.version = len(state.history)
            plan.last_replan_reason = state.replan_reason
        for rel, text in state.files.items():
            path = checked_path(self.box.root, rel)
            before = path.read_bytes() if path.exists() else None
            path.parent.mkdir(exist_ok=True, parents=True)
            data = text.encode("utf8")
            path.write_bytes(data)
            self.box.changes[rel] = (before, data)
        freeze_candidate(self.box)
        return state

    def save(self, task: str, run_id: str, budget: BudgetState, cursor: Cursor,
             plan: PlanState | None, response: LLMResponse | None = None,
             stop: str | None = None, *, ledger: dict[str, Any] | None = None, in_flight: str | None = None,
             main_messages: list[dict[str, Any]] | None = None) -> SnapshotV2:
        if not self.binding or not self.lock.is_locked:
            raise RuntimeError("检查点未启动")
        if self._finished:
            raise RuntimeError("检查点已结束，不能追加写入")
        # 旧回调重新获得锁时，根任务可能已有别的尝试完成了发布。
        current = _sha(self.path.read_bytes()) if self.path.is_file() else None
        if current != self._published:
            raise RuntimeError("检查点已由其他写入者更新，拒绝旧状态覆盖")
        if in_flight and self.before_dispatch:
            # 可丢弃测试的重试从上个已确认位置开始，不能重复追加 assistant 请求和历史。
            prior = load_snapshot(self.path)
            if isinstance(prior, SnapshotV2) and response is not None and prior.response == response:
                cursor = prior.cursor
            self.before_dispatch(in_flight)
        if not self.root_run_id:
            self.root_run_id = run_id
        candidate = freeze_candidate(self.box)
        delivery = (freeze_delivery(candidate, run_id=run_id, stop_reason=stop, closeout=cursor.closeout)
                    if stop else None)
        # 丢弃只在新快照替代了旧未确认标记后生效。重发仅预留额度时尚未派发。
        confirmed = self.control_seq if in_flight else self._pending_seq
        if self.resolution_seq > self.control_seq and (
            self.discard_in_flight is not None or any(
                item.get("sent") and item.get("retry_of") in self.retry_ids
                for item in (ledger or {}).get("records", ())
            )
        ):
            confirmed = max(confirmed, self.resolution_seq)
        snapshot = SnapshotV2(
            task=task, run_id=run_id, budget=budget, cursor=cursor, binding=self.binding,
            root_run_id=self.root_run_id, parent_run_id=self.parent_run_id,
            sequence=self.sequence + 1,
            control_seq=confirmed, upgraded_from=self._upgraded_from,
            tool_cursor=len(cursor.receipts), in_flight=in_flight, ledger=ledger or {},
            baseline_digest=self.baseline_digest, file_hashes=change_hashes(dict(candidate.changes)),
            files={k: after.decode("utf8") for k, (_, after) in candidate.changes.items()},
            delivery=delivery, main_messages=main_messages,
            items=plan.items if plan else [], history=plan.history if plan else [],
            replan_reason=plan.last_replan_reason if plan else None,
            state="finished" if stop else ("pending" if response else "ready"),
            response=response, stop=stop,
        )
        self._published = _save(self.path, snapshot)
        self._finished = snapshot.state == "finished"
        self.sequence = snapshot.sequence
        if self.control_seq != snapshot.control_seq:
            self.control_seq = snapshot.control_seq
            self._pending_seq = max(self._pending_seq, self.control_seq)
            if self.on_control_persisted is not None:
                self.on_control_persisted(snapshot.control_seq)
        return snapshot

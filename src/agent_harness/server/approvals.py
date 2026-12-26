"""托管任务的单次执行授权。网页只提交决定，最终派发由当前持锁的尝试完成。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from time import time
from typing import Any
from uuid import uuid4

from agent_harness.loop.checkpoint import Checkpoint, SnapshotV2, load_snapshot
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.server.managed_store import StoreError
from agent_harness.server.storage import SQLiteRunStore
from agent_harness.tools.builtin import RunPytestArgs
from agent_harness.tools.development import CommandArgs
from agent_harness.tools.permissions import (
    AutoApprovePolicy, PermissionDecision, PermissionLevel, WriteGuardFn, execution_purpose,
)


class ManagedPermissionPolicy(AutoApprovePolicy):
    def __init__(self, store: SQLiteRunStore, row: dict, *, scopes: frozenset[str], commands: bool,
                 timeout: float, write_guard: WriteGuardFn | None, check_cancel: Callable[[], None]):
        super().__init__(write_guard=write_guard, allowed_high_risk_tools=frozenset())
        self.store, self.row, self.timeout = store, row, timeout
        self.scopes = scopes
        self.commands = commands
        self.check_cancel = check_cancel
        self.checkpoint: Checkpoint | None = None
        self._authorized: tuple[str | None, dict, int, int | None] | None = None

    def attach(self, checkpoint: Checkpoint) -> None:
        self.checkpoint = checkpoint
        checkpoint.before_dispatch = self.claim
        checkpoint.binding_context["pytest_scopes"] = sorted(self.scopes)

    def _snapshot(self) -> SnapshotV2:
        if self.checkpoint is None:
            raise RuntimeError("托管操作未绑定检查点")
        state = load_snapshot(self.checkpoint.path)
        if not isinstance(state, SnapshotV2):
            raise ValueError("托管操作需要 V2 检查点")
        return state

    def _action(self, tool: str, purpose: str, args: dict, state: SnapshotV2) -> dict:
        system = purpose not in {"self_test", "command"}
        records = state.ledger.get("records", ())
        request_id = next((r["request_id"] for r in reversed(records)
                           if r.get("node") == "main" and r.get("phase") == "settled"), None)
        if not system:
            calls = state.response.tool_calls if state.response else ()
            if state.tool_cursor >= len(calls) or calls[state.tool_cursor].name != tool:
                raise StoreError(409, "当前待执行动作与检查点不一致")
            call = calls[state.tool_cursor]
            schema = RunPytestArgs if tool == "run_pytest" else CommandArgs
            if schema.model_validate_json(call.arguments_raw).model_dump() != args:
                raise StoreError(409, "执行参数与已保存的模型动作不一致")
        batch = uuid4().hex
        current = freeze_candidate(self.checkpoint.box)
        revision = state.cursor.closeout.revision if state.cursor.closeout else 0
        if (args.get("revision", revision) != revision
                or args.get("candidate_digest", current.digest) != current.digest):
            raise StoreError(409, "授权针对的候选版本已经变化")
        action = dict(
            root_run_id=self.row["root_run_id"], run_id=self.row["run_id"], generation=self.row["generation"],
            response_id=batch if system else request_id or call.id,
            tool_call_id=None if system else call.id,
            operation_index=state.tool_cursor, purpose=purpose, tool=tool, revision=revision,
            candidate_digest=current.digest, arguments_digest=manifest_digest(args),
            arguments={key: value for key, value in args.items() if key in {
                "target", "targets", "keyword", "command", "path", "timeout_sec",
                "timeout_retries", "dependency_baseline", "original_tests",
            }},
        )
        action["digest"] = manifest_digest(action)
        return action

    async def authorize(self, tool_name: str, level: PermissionLevel, args: dict[str, Any]) -> PermissionDecision:
        self.check_cancel()
        if level != PermissionLevel.HIGH_RISK:
            return await super().authorize(tool_name, level, args)
        self._authorized = None
        try:
            purpose = execution_purpose(tool_name, args)
        except ValueError:
            return PermissionDecision(allowed=False, reason="执行目的不在授权范围内")
        state = self._snapshot()
        action = self._action(tool_name, purpose, args, state)
        if purpose in self.scopes or (purpose == "command" and self.commands):
            self._authorized = None, action, state.sequence, None
            return PermissionDecision(allowed=True, reason="已明确授权本次执行目的")

        approval_id = uuid4().hex
        run_id, generation = self.row["run_id"], self.row["generation"]
        expiry = time() + self.timeout
        await self.store.create_approval(run_id, generation, approval_id=approval_id,
                                         action=action, expires_at=expiry)
        while True:
            self.check_cancel()
            record = await self.store.get_approval(self.row["owner_id"], run_id, approval_id)
            status = record["status"]
            if status != "pending":
                break
            if time() >= expiry:
                try:
                    await self.store.expire_approval(run_id, generation, approval_id)
                except StoreError as exc:
                    if exc.status_code != 409:
                        raise
                continue
            await asyncio.sleep(min(0.08, max(0, expiry - time())))
        self.check_cancel()
        if status not in {"approved", "denied", "expired"}:
            raise StoreError(409, "审批已失效")
        if status == "approved" and time() < expiry:
            # 批准和领取之间可能另存快照。此时尚无执行结果可确认，序号只随单次凭据保留。
            self._authorized = approval_id, action, state.sequence, record["seq"]
            return PermissionDecision(allowed=True, requires_confirmation=True, reason="本次动作已获批准")
        if not self.checkpoint.stage_control(record["seq"]):
            raise StoreError(409, "这条操作指令已经消费")
        reason = "本次操作被拒绝" if status == "denied" else "审批已过期"
        return PermissionDecision(allowed=False, requires_confirmation=True, reason=reason)

    def claim(self, in_flight: str) -> None:
        """与数据库的取消意图、代次和最新决定串行化。检查点发布失败时不会进入处理函数。"""
        self.check_cancel()
        approval_id, digest, command_seq = None, "", None
        if self._authorized is not None:
            approval_id, action, sequence, command_seq = self._authorized
            self._authorized = None
            if (self.checkpoint.sequence != sequence
                    or freeze_candidate(self.checkpoint.box).digest != action["candidate_digest"]):
                raise StoreError(409, "待执行操作已不属于获批版本")
            if in_flight.startswith("verification:"):
                purpose = in_flight.partition(":")[2]
                purpose = "requirement_coverage" if purpose == "coverage" else purpose
                if purpose != action["purpose"]:
                    raise StoreError(409, "验收目的与批准范围不同")
            elif in_flight != f"{action['tool']}:{action['tool_call_id']}":
                raise StoreError(409, "待执行工具与批准范围不同")
            digest = action["digest"]
        elif in_flight.startswith(("run_pytest:", "run_command:", "verification:")):
            raise StoreError(409, "没有本次操作的授权凭据")
        self.store.claim_action(self.row["run_id"], self.row["generation"],
                                approval_id=approval_id, digest=digest)
        # 领取成功后才等待结果落盘。执行中快照仍保留上一次已确认的序号。
        if command_seq is not None and not self.checkpoint.stage_control(command_seq):
            raise StoreError(409, "这条操作指令已经消费")

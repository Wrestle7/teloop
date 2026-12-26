"""根任务共享的请求账本。只有协调器持久化，网络等待不占账本锁。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from hashlib import sha256
import json
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from agent_harness.config import AgentConfig, public_model_id
from agent_harness.loop.llm import LLMClient, LLMResponse, request_output_limit
from agent_harness.schemas import BudgetState, LimitReason
from agent_harness.trace import JsonlTraceWriter


class BudgetExceeded(RuntimeError):
    def __init__(self, reason: str):
        self.reason = LimitReason(reason)
        super().__init__(f"请求未获预算授权（{reason}）")


class RequestUncertain(RuntimeError):
    def __init__(self, request_id: str, budget: BudgetState):
        self.request_id = request_id
        self.budget = budget.model_copy(deep=True)
        super().__init__(f"请求 {request_id} 已发出，计费结果待核对，保留 ${budget.reserved_cost_usd:.8f}，未自动重试")


class LedgerPersistenceError(RuntimeError):
    """持久化状态不确定，必须立即停止本代派发。"""


class ModelRequestPool:
    """服务或评测进程持有共享池，根任务还持有自己的两个请求名额。"""

    def __init__(self, limit: int = 4):
        if type(limit) is not int or limit < 1:
            raise ValueError("模型请求并发上限必须为正整数")
        self.limit = limit
        self._slots = asyncio.BoundedSemaphore(limit)
        self.active = self.peak = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        async with self._slots:
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                yield
            finally:
                self.active -= 1


class RequestRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    request_id: str
    node: str
    step: int = Field(ge=1)
    attempt: int = Field(ge=1)
    input_digest: str
    pricing_digest: str
    input_bound: int | None
    output_limit: int | None
    reserve_usd: float = Field(ge=0, allow_inf_nan=False)
    phase: Literal["reserved", "sent", "unknown", "settled", "released"] = "reserved"
    sent: bool = False
    retry_of: str | None = None
    response: LLMResponse | None = None
    reason: str = ""


class _Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    pricing_digest: str
    origin: BudgetState
    steps_used: int | None = Field(default=None, ge=0)
    records: list[RequestRecord]
    exploration: dict[str, Any] | None = None
    explorer_advice: dict[str, Any] | None = None
    coordination: dict[str, Any] | None = None


Persist = Callable[[str, int, str, LLMResponse | None], None]


def _payload(messages: list[dict], tools: list[dict]) -> tuple[str, int]:
    data = json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode()
    # 大输入的附加准入检查。实际预占始终采用完整上下文上界，不能用字节数替代分词上界。
    return sha256(data).hexdigest(), len(data) + 256 + 32 * (len(messages) + len(tools))


class BudgetLedger:
    def __init__(
        self, config: AgentConfig, budget: BudgetState, *, pool: ModelRequestPool | None = None,
        snapshot: dict | None = None, persist: Persist | None = None, trace: JsonlTraceWriter | None = None,
        retry_request: str | tuple[str, ...] | list[str] | None = None, legacy: bool = False,
    ):
        self.config = config.model_copy(deep=True)
        self.budget = budget
        self.pool = pool or ModelRequestPool()
        self.local = ModelRequestPool(2)
        self._lock = asyncio.Lock()
        self._persist = persist
        self._trace = trace
        self._failed = False
        self._approved = frozenset([retry_request] if isinstance(retry_request, str) else retry_request or ())
        self._records: dict[str, RequestRecord] = {}
        self.exploration: dict[str, Any] | None = None
        self.explorer_advice: dict[str, Any] | None = None
        self.coordination: dict[str, Any] | None = None
        if legacy:
            budget.physical_requests_complete = False
        self._origin = budget.model_copy(deep=True)
        if snapshot:
            saved = _Snapshot.model_validate(snapshot)
            if saved.pricing_digest != self.config.pricing_digest:
                raise ValueError("计价配置与已保存的请求账本不一致")
            self._origin = saved.origin
            self.exploration = saved.exploration
            self.explorer_advice = saved.explorer_advice
            self.coordination = saved.coordination
            for entry in saved.records:
                if (entry.request_id in self._records or entry.pricing_digest != saved.pricing_digest
                        or (entry.phase == "settled") != (entry.response is not None)
                        or (entry.phase in {"sent", "unknown", "settled"} and not entry.sent)):
                    raise ValueError("请求记录存在重复或状态不一致")
                # 只有落盘 sent 后才可能访问模型。reserved 尚未出站，可以撤销。
                if entry.phase == "reserved":
                    entry = entry.model_copy(update={"phase": "released", "reason": "before_send"})
                elif entry.phase == "sent":
                    entry = entry.model_copy(update={"phase": "unknown", "reason": "interrupted"})
                self._records[entry.request_id] = entry
            if saved.steps_used is not None:
                if budget.steps_used and budget.steps_used != saved.steps_used:
                    raise ValueError("账本与检查点的逻辑步号不一致")
                budget.steps_used = saved.steps_used
        self._sync()
        self._start = budget.model_copy(deep=True)
        self._sync()
        if self._approved.difference(self.unresolved):
            raise ValueError("只能确认本任务尚待核对的物理请求")

    @property
    def unresolved(self) -> tuple[str, ...]:
        acknowledged = {r.retry_of for r in self._records.values() if r.sent}
        return tuple(r.request_id for r in self._records.values()
                     if r.phase == "unknown" and r.request_id not in acknowledged)

    @property
    def unresolved_nodes(self) -> dict[str, tuple[str, int]]:
        return {key: (self._records[key].node, self._records[key].step) for key in self.unresolved}

    @property
    def authorized_nodes(self) -> dict[str, tuple[str, int]]:
        return {key: value for key, value in self.unresolved_nodes.items() if key in self._approved}

    @property
    def explorer_pending(self) -> bool:
        return self.exploration is not None

    def finish_exploration(self) -> None:
        if self.exploration and self.exploration.get("advice"):
            self.explorer_advice = self.exploration["advice"]
        self.exploration = None

    def snapshot(self) -> dict:
        self._check()
        return _Snapshot(
            pricing_digest=self.config.pricing_digest, origin=self._origin,
            records=list(self._records.values()), exploration=self.exploration, steps_used=self.budget.steps_used,
            coordination=self.coordination, explorer_advice=self.explorer_advice,
        ).model_dump(mode="json", exclude={
            name for name in ("coordination", "explorer_advice") if getattr(self, name) is None
        })

    def node_usage(self, node: str) -> dict:
        """同一逻辑步的重试只加物理次数。已会计的历史记录不会因重启被累加。"""
        records = [item for item in self._records.values() if item.node == node]
        usage = [item.response.usage for item in records if item.response is not None]
        return {
            "steps": len({item.step for item in records}),
            "physical_requests": sum(item.sent for item in records),
            "unknown_requests": sum(item.phase == "unknown" for item in records),
            "total_tokens": sum(t.total_tokens for t in usage),
            "total_cost_usd": round(sum(t.cost_usd for t in usage), 8),
        }

    def _protected_steps(self, node: str) -> int:
        if node in {"explore_a", "explore_b"}:
            return 6
        if node == "review":
            return 2
        return int(node != "main")

    def team_admission(self) -> None:
        """在启动前核对两路各两步与主循环的最小空间。真正发送仍须锁内逐笔预占。"""
        self._check()
        if self.config.max_steps - self.budget.steps_used < 10:
            raise BudgetExceeded("step_limit")
        if self.config.request_limit - self.budget.physical_requests < 10:
            raise BudgetExceeded("request_limit")
        cost, _ = self._quote(True, 0)
        cfg = self.config
        reserve = cfg.main_cost_reserve_usd or cfg.max_cost_usd * 0.2
        if round(self.budget.total_cost_usd + self.budget.reserved_cost_usd + cost * 2 + reserve, 8) > cfg.max_cost_usd:
            raise BudgetExceeded("main_reserve")

    def assistant_admission(self, node: str) -> None:
        """入口预检与实际调度共用规则，预检本身不消耗预算。"""
        if node in {"explore_a", "explore_b"}:
            self.team_admission()
            return
        if node not in {"review", "explorer"}:
            raise ValueError("未登记的助手")
        self._check()
        if self.config.max_steps - self.budget.steps_used < 3:
            raise BudgetExceeded("step_limit")
        if self.config.request_limit - self.budget.physical_requests < 3:
            raise BudgetExceeded("request_limit")
        self._quote(True, 0)

    def _check(self) -> None:
        if self._failed:
            raise LedgerPersistenceError("请求账本写入失败，已停止派发")

    def _sync(self) -> None:
        """按物理请求 ID 汇总实际用量和在途风险，不累加多次恢复时的累计值。"""
        aggregate = self._origin.model_copy()
        start = getattr(self, "_start", self._origin)
        unpriced = self.config.pricing_mode == "unknown"
        for entry in self._records.values():
            aggregate.physical_requests += int(entry.sent)
            aggregate.unknown_requests += int(entry.phase == "unknown")
            hold = entry.phase in {"reserved", "sent", "unknown"}
            if entry.response is not None:
                aggregate.record_usage(entry.response.usage)
                aggregate.unpriced_requests += int(unpriced)
                hold = unpriced or not entry.response.usage.reported
            if hold:
                aggregate.reserved_cost_usd = round(aggregate.reserved_cost_usd + entry.reserve_usd, 8)
        aggregate.delta_tokens = aggregate.total_tokens - start.total_tokens
        aggregate.unknown_request_ids = tuple(r.request_id for r in self._records.values() if r.phase == "unknown")
        aggregate.delta_requests = aggregate.physical_requests - start.physical_requests
        aggregate.delta_cost_usd = round(aggregate.total_cost_usd - start.total_cost_usd, 8)
        # 不能重新绑定 budget，取消、检查点、主循环必须一直读同一个对象。
        for name in BudgetState.model_fields:
            if name not in {"steps_used", "consecutive_validation_errors"}:
                setattr(self.budget, name, getattr(aggregate, name))

    def _write(self, entry: RequestRecord) -> None:
        self._check()
        previous = self._records.get(entry.request_id)
        self._records[entry.request_id] = entry
        self._sync()
        if self._persist:
            try:
                self._persist(entry.node, entry.step, entry.phase, entry.response)
            except Exception as exc:
                self._failed = True
                # 不把尚未确认落盘的响应展示为已结算。恢复必须重读根任务快照。
                if previous is None:
                    del self._records[entry.request_id]
                else:
                    self._records[entry.request_id] = previous
                self._sync()
                raise LedgerPersistenceError("请求账本写入失败，禁止继续发送") from exc
        if self._trace:
            # Trace 以物理请求 ID 关联各阶段。完整状态仅保存在私有检查点和最终预算。
            public: dict[str, Any] = {"request_id": entry.request_id, "node": entry.node}
            if entry.phase == "reserved":
                public.update(entry.model_dump(mode="json", exclude_none=True, include={
                    "input_digest", "pricing_digest", "input_bound", "output_limit", "reserve_usd",
                    "attempt", "retry_of",
                }))
            elif entry.phase == "sent":
                public["physical_requests"] = self.budget.physical_requests
            elif entry.response is not None:
                served = public_model_id(entry.response.usage.served_model)
                requested = public_model_id(self.config.model)
                public.update(requested_model=requested,
                              model_mismatch=(served != requested) if served and requested else None)
                public.update(usage=entry.response.usage.model_dump(mode="json"),
                              total_tokens=self.budget.total_tokens, total_cost_usd=self.budget.total_cost_usd,
                              reserved_cost_usd=self.budget.reserved_cost_usd)
            else:
                public.update(reason=entry.reason, reserved_cost_usd=self.budget.reserved_cost_usd)
            self._trace.write_event(step=entry.step, event_type=f"request_{entry.phase}", payload=public)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        # 等待本任务名额不占服务槽位。退避、审批和工具执行均在上下文之外。
        async with self.local.slot(), self.pool.slot():
            yield

    def _quote(self, assistant: bool, size: int) -> tuple[float, int | None]:
        cfg = self.config
        output = cfg.max_output_tokens
        if assistant:
            output = min(output or cfg.assistant_max_output_tokens, cfg.assistant_max_output_tokens)
        available = round(cfg.max_cost_usd - self.budget.total_cost_usd - self.budget.reserved_cost_usd, 8)
        if available <= 0:
            raise BudgetExceeded("cost_limit")
        if cfg.input_bound is not None and size > cfg.input_bound:
            raise BudgetExceeded("input_too_large")
        if cfg.pricing_mode == "local_zero":
            return 0.0, output
        if cfg.pricing_mode == "unknown" or cfg.input_bound is None or output is None:
            if assistant:
                raise BudgetExceeded("unknown_price" if cfg.pricing_mode == "unknown" else "unknown_input_bound")
            # 主任务沿用既有软阈值。缺少可信最坏费用时，不能把同一份剩余额度再分配。
            return available, output
        cost = max(cfg.estimate_cost_usd(cfg.input_bound, output, cached)
                   for cached in (0, cfg.input_bound))
        reserve = (cfg.main_cost_reserve_usd or cfg.max_cost_usd * 0.2) if assistant else 0
        if round(cost + reserve, 8) > available:
            raise BudgetExceeded("main_reserve" if assistant and cost <= available else "cost_limit")
        return cost, output

    async def reserve(self, node: str, step: int, messages: list[dict], tools: list[dict]) -> RequestRecord:
        digest, size = _payload(messages, tools)
        async with self._lock:
            self._check()
            same = [r for r in self._records.values() if (r.node, r.step) == (node, step)]
            if same:
                last = same[-1]
                if last.input_digest != digest:
                    raise ValueError("同一节点逻辑步的请求内容已变化")
                if last.phase == "settled":
                    return last.model_copy(deep=True)
                if last.phase in {"reserved", "sent"}:
                    raise RequestUncertain(last.request_id, self.budget)
            risk = self.unresolved
            retry_of = None
            if risk:
                # 重授权后可能在出站前再次中断。只按仍待核对的原请求绑定，
                # 后续未发送且已撤销的预留不构成新授权，不会遮挡原请求。
                retry_of = next((key for key, logical in self.authorized_nodes.items()
                                 if logical == (node, step)), None)
                if retry_of is None:
                    blocked = next((key for key in risk if key not in self._approved), risk[0])
                    raise RequestUncertain(blocked, self.budget)
            assistant = node != "main"
            keep = self._protected_steps(node)
            if ((node in {"explore_a", "explore_b"} and step not in {1, 2})
                    or (node == "review" and step != 1)):
                raise BudgetExceeded("node_step_limit")
            pending = sum(r.phase == "reserved" for r in self._records.values())
            if self.budget.physical_requests + pending >= self.config.request_limit - keep:
                raise BudgetExceeded("request_limit")
            if (step > self.config.max_steps or
                    self.budget.steps_used + int(assistant and not same) > self.config.max_steps - keep):
                raise BudgetExceeded("step_limit")
            cost, output = self._quote(assistant, size)
            entry = RequestRecord(
                request_id=uuid4().hex, node=node, step=step, attempt=len(same) + 1, input_digest=digest,
                pricing_digest=self.config.pricing_digest, input_bound=self.config.input_bound,
                output_limit=output, reserve_usd=cost, retry_of=retry_of,
            )
            previous_steps = self.budget.steps_used
            if assistant and not same:
                self.budget.steps_used += 1
            elif not assistant:
                self.budget.steps_used = max(self.budget.steps_used, step)
            try:
                self._write(entry)
            except LedgerPersistenceError:
                self.budget.steps_used = previous_steps
                raise
            return entry

    async def mark_sent(self, request_id: str) -> None:
        async with self._lock:
            entry = self._records[request_id]
            if entry.phase != "reserved":
                raise ValueError("重复发送或缺少预留")
            self._write(entry.model_copy(update={"phase": "sent", "sent": True}))

    async def settle(self, request_id: str, response: LLMResponse) -> bool:
        async with self._lock:
            entry = self._records[request_id]
            if entry.phase == "settled":
                if entry.response != response:
                    raise ValueError("重复返回的响应与已保存的结果不同")
                return False
            if entry.phase == "unknown":
                # 中断时已封存的旧代请求不得覆盖新代响应或工具游标。风险保留待人工对账。
                return False
            if entry.phase != "sent":
                raise ValueError("未发送的请求不能结算")
            self._write(entry.model_copy(update={
                "phase": "settled", "response": response.model_copy(deep=True), "reason": "",
            }))
            return True

    async def abandon(self, request_id: str, *, confirmed_unbilled: bool = False) -> None:
        async with self._lock:
            entry = self._records[request_id]
            if entry.phase in {"settled", "released"}:
                return
            if confirmed_unbilled or not entry.sent:
                phase, reason = "released", "confirmed_unbilled" if entry.sent else "before_send"
            else:
                phase, reason = "unknown", "incomplete_response"
            self._write(entry.model_copy(update={"phase": phase, "reason": reason}))

    async def call(self, llm: LLMClient, messages: list[dict], tools: list[dict], *,
                   node: str, step: int) -> LLMResponse:
        from agent_harness.loop.errors import confirmed_unbilled

        # 缓存命中不等待模型槽位。摘要匹配和深拷贝仍走同一套校验。
        if any(r.node == node and r.step == step and r.phase == "settled" for r in self._records.values()):
            cached = await self.reserve(node, step, messages, tools)
            if cached.response is None:
                raise ValueError("已结算的请求缺少响应")
            return cached.response
        async with self.slot():
            entry = await self.reserve(node, step, messages, tools)
            if entry.response is not None:
                return entry.response
            # 等到槽位和预算均通过才初始化传输。配置错误不写 sent，不占用物理请求。
            prepare = getattr(llm, "prepare_request", None)
            if prepare is not None:
                try:
                    prepare()
                except BaseException:
                    await self.abandon(entry.request_id)
                    raise
            try:
                await self.mark_sent(entry.request_id)
                with request_output_limit(entry.output_limit):
                    response = await llm.chat(messages, tools)
            except LedgerPersistenceError:
                raise
            except asyncio.CancelledError:
                await self.abandon(entry.request_id)
                raise
            except Exception as exc:
                released = confirmed_unbilled(exc)
                await self.abandon(entry.request_id, confirmed_unbilled=released)
                if not released:
                    raise RequestUncertain(entry.request_id, self.budget) from exc
                raise
            await self.settle(entry.request_id, response)
            return response

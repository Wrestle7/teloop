"""核心协议与数据契约（Pydantic v2）。

所有跨模块流转的数据（消息、工具调用/结果、预算状态、终止原因、Trace 事件）
统一在此定义，确保 Loop、Tools、Trace、Evals 之间契约清晰且可序列化。
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from agent_harness.closeout import CloseoutState


class Role(StrEnum):
    """对齐 OpenAI / DeepSeek Chat Completions 协议的消息角色。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class StopReason(StrEnum):
    """Agent Loop 的显式终止原因（有限状态机终态枚举）。"""

    COMPLETED = "completed"
    VERIFIER_FAILED = "verifier_failed"
    MAX_STEPS = "max_steps"
    MAX_COST = "max_cost"
    LOOP_DETECTED = "loop_detected"
    VALIDATION_EXHAUSTED = "validation_exhausted"
    ERROR = "error"


class LimitReason(StrEnum):
    """细分本次预算准入结论。保留原 StopReason 供历史报表分组。"""

    REQUEST_LIMIT = "request_limit"
    COST_LIMIT = "cost_limit"
    STEP_LIMIT = "step_limit"
    NODE_STEP_LIMIT = "node_step_limit"
    INPUT_TOO_LARGE = "input_too_large"
    UNKNOWN_INPUT_BOUND = "unknown_input_bound"
    UNKNOWN_PRICE = "unknown_price"
    MAIN_RESERVE = "main_reserve"

    @classmethod
    def recorded(cls, value: object) -> LimitReason | None:
        if not isinstance(value, str):
            return None
        try:
            return cls(value)
        except ValueError:
            return None


class LimitRecord(BaseModel):
    """仅在有明确决策时扩展序列化结果，旧游标、摘要和试次不补空字段。"""

    limit_reason: LimitReason | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        data = handler(self)
        if self.limit_reason is None:
            data.pop("limit_reason", None)
        return data


class ToolCall(BaseModel):
    """模型发出的一次工具调用请求。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments_raw: str = Field(default="{}")


class ToolResult(BaseModel):
    """工具执行后的结构化结果。

    注意：工具执行失败（如参数校验错、文件不存在、pytest 失败/超时）
    不会直接抛异常终止 Loop，而是封装为 ok=False 的 ToolResult 回传给模型自愈。
    """

    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    ok: bool
    content: str
    error_type: str | None = None
    duration_ms: float = Field(default=0.0, ge=0.0)
    exit_code: int | None = None


class TokenUsage(BaseModel):
    """单次 LLM 调用的 Token 与费用统计。"""

    model_config = ConfigDict(extra="forbid")

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    cached_prompt_tokens: int = Field(default=0, ge=0)
    cost_cny: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    served_model: str | None = None
    reported: bool = True

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        result = handler(self)
        if self.reported:
            # 兼容已有响应档案的逐字段校验和指纹。
            result.pop("reported", None)
        return result


class BudgetState(BaseModel):
    """单次任务运行期间的实时预算与状态追踪器。"""

    model_config = ConfigDict(extra="forbid")

    steps_used: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    total_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    total_cost_cny: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    cached_prompt_tokens: int = Field(default=0, ge=0)
    physical_requests: int = Field(default=0, ge=0)
    physical_requests_complete: bool = True
    reserved_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    unknown_requests: int = Field(default=0, ge=0)
    unknown_request_ids: tuple[str, ...] = ()
    missing_usage_requests: int = Field(default=0, ge=0)
    unpriced_requests: int = Field(default=0, ge=0)
    delta_requests: int = Field(default=0, ge=0)
    delta_tokens: int = Field(default=0, ge=0)
    delta_cost_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    consecutive_validation_errors: int = Field(default=0, ge=0)

    def record_usage(self, usage: TokenUsage) -> None:
        """累加单次模型调用的 Token 与费用。"""
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.total_tokens += usage.total_tokens
        self.cached_prompt_tokens += usage.cached_prompt_tokens
        self.total_cost_usd = round(self.total_cost_usd + usage.cost_usd, 8)
        if usage.cost_cny is not None:
            self.total_cost_cny = round((self.total_cost_cny or 0.0) + usage.cost_cny, 8)
        self.missing_usage_requests += int(not usage.reported)
        self.delta_tokens += usage.total_tokens
        self.delta_cost_usd = round(self.delta_cost_usd + usage.cost_usd, 8)


class TraceEvent(BaseModel):
    """单条 JSONL Trace 日志记录。"""

    model_config = ConfigDict(extra="forbid")

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    run_id: str = Field(min_length=1)
    step: int = Field(ge=0)
    event_type: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


class RunSummary(LimitRecord):
    """单次 Agent 运行的最终汇总结果。"""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1)
    stop_reason: StopReason
    final_answer: str = ""
    budget: BudgetState = Field(default_factory=BudgetState)
    trace_path: str | None = None
    closeout: CloseoutState | None = None

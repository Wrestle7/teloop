"""报错分类器（Error Taxonomy）、指数退避重试与写超时状态探针。

核心策略（绝不把所有异常一锅炖）：
1. SELF_HEAL：参数校验错、编辑未命中、路径越界等 -> 封装 ToolResult 回传模型自愈。
2. TRANSIENT_RETRY：网络超时、连接中断、429 限流、5xx 服务端错 -> 指数退避重试。
3. WRITE_TIMEOUT_PROBE：写操作超时 -> 先查目标状态（是否已落盘），防重复副作用。
4. NON_RECOVERABLE：400 协议错、401/403 鉴权错、404 等 -> 零重试直接熔断。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

import httpx

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    InternalServerError,
    RateLimitError,
)
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.loop.llm import LLMClient, LLMResponse
from agent_harness.trace import JsonlTraceWriter

if TYPE_CHECKING:
    from agent_harness.runtime.budget import BudgetLedger


class ErrorCategory(StrEnum):
    """统一的故障处理分类枚举。"""

    SELF_HEAL = "self_heal"
    TRANSIENT_RETRY = "transient_retry"
    WRITE_TIMEOUT_PROBE = "write_timeout_probe"
    NON_RECOVERABLE = "non_recoverable"


class RetryPolicy(BaseModel):
    """面向临时网络/服务端故障的指数退避重试配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_retries: int = Field(default=3, ge=0, le=10)
    base_delay_sec: float = Field(default=0.5, ge=0.0, le=30.0)
    max_delay_sec: float = Field(default=8.0, ge=0.0, le=60.0)

    def compute_delay(self, attempt: int) -> float:
        """计算第 attempt 次重试前应等待的秒数（attempt 从 0 开始）。"""
        return min(self.base_delay_sec * (2**attempt), self.max_delay_sec)


def classify_llm_exception(exc: Exception) -> ErrorCategory:
    """将 LLM 调用异常分类为可退避重试（TRANSIENT_RETRY）或不可恢复（NON_RECOVERABLE）。"""
    if isinstance(
        exc,
        (
            APITimeoutError,
            APIConnectionError,
            RateLimitError,
            InternalServerError,
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionError,
        ),
    ):
        return ErrorCategory.TRANSIENT_RETRY

    if isinstance(exc, APIStatusError):
        status = getattr(exc, "status_code", None)
        if status == 429 or (isinstance(status, int) and status >= 500):
            return ErrorCategory.TRANSIENT_RETRY
        return ErrorCategory.NON_RECOVERABLE

    return ErrorCategory.NON_RECOVERABLE


def classify_tool_error(error_type: str | None) -> ErrorCategory:
    """将工具返回的 error_type 映射到对应处理策略。"""
    if error_type in {
        "validation_error",
        "edit_error",
        "unknown_tool",
        "path_violation",
        "permission_denied",
        "pytest_failed",
        "pytest_error",
        "tool_error",
        "timeout",
    }:
        return ErrorCategory.SELF_HEAL
    if error_type == "write_timeout":
        return ErrorCategory.WRITE_TIMEOUT_PROBE
    if error_type == "transient_error":
        return ErrorCategory.TRANSIENT_RETRY
    return ErrorCategory.NON_RECOVERABLE


def confirmed_unbilled(exc: Exception) -> bool:
    """明确的拒绝或建立连接失败才可释放。读超时、连接重置和 5xx 保留风险。"""
    if isinstance(exc, APIStatusError):
        return exc.status_code in {400, 401, 403, 404, 422, 429}
    cause = exc.__cause__ if isinstance(exc, APIConnectionError) else exc
    return isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


async def call_llm_with_retry(
    llm: LLMClient,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    retry_policy: RetryPolicy,
    trace: JsonlTraceWriter | None = None,
    step: int = 0,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ledger: BudgetLedger | None = None,
    node: str = "main",
) -> LLMResponse:
    """带报错分类与指数退避的 LLM 调用封装。

    - 400 / 401 等 NON_RECOVERABLE 错误：立即抛出，零重试；
    - 绑定账本时，只有确认未发送或未计费的瞬时错误允许退避重试。
    """
    attempt = 0
    while True:
        try:
            if ledger is not None:
                return await ledger.call(llm, messages, tools, node=node, step=step)
            return await llm.chat(messages, tools)
        except Exception as exc:
            category = classify_llm_exception(exc)
            if category != ErrorCategory.TRANSIENT_RETRY or attempt >= retry_policy.max_retries:
                raise

            delay = retry_policy.compute_delay(attempt)
            attempt += 1
            if trace is not None:
                trace.write_event(
                    step=step,
                    event_type="llm_retry",
                    payload={
                        "attempt": attempt,
                        "max_retries": retry_policy.max_retries,
                        "delay_sec": delay,
                        "category": category.value,
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
            await sleep_fn(delay)


ProbeOutcome = Literal["applied", "not_applied", "uncertain"]


class WriteProbeResult(BaseModel):
    """写操作执行或超时探针后的结构化状态。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    succeeded: bool
    timed_out: bool = False
    probe_state: ProbeOutcome | None = None
    message: str


async def execute_write_with_state_probe(
    write_coro_factory: Callable[[], Awaitable[None]],
    probe_state_fn: Callable[[], ProbeOutcome],
    *,
    timeout_sec: float,
) -> WriteProbeResult:
    """执行带超时状态探针的写操作，避免超时后盲目重试产生重复副作用。"""
    try:
        await asyncio.wait_for(write_coro_factory(), timeout=timeout_sec)
        return WriteProbeResult(succeeded=True, timed_out=False, message="写入成功")
    except asyncio.TimeoutError:
        state = probe_state_fn()
        if state == "applied":
            return WriteProbeResult(
                succeeded=True,
                timed_out=True,
                probe_state="applied",
                message="写入操作触发超时，但状态探针确认改动已成功落盘，未重复写入（防重复副作用）。",
            )
        if state == "not_applied":
            return WriteProbeResult(
                succeeded=False,
                timed_out=True,
                probe_state="not_applied",
                message="写入操作超时，状态探针确认目标文件尚未被修改，可安全重试。",
            )
        return WriteProbeResult(
            succeeded=False,
            timed_out=True,
            probe_state="uncertain",
            message="写入操作超时且目标文件处于不确定状态，请先调用 read_file 检查最新内容，禁止盲目重复写入。",
        )

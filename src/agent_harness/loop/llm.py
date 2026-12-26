"""OpenAI 兼容 LLM 通信抽象层。

设计要点：
1. Agent Loop 只依赖极薄的 LLMClient 协议（单方法 chat），不与网络 SDK 硬耦合。
2. OpenAICompatibleLLMClient 统一对接所有 OpenAI Chat Completions 兼容端点，
   并兼容部分自部署模型服务（如 vLLM）偶尔省略 usage 字段的情况。
"""

from __future__ import annotations

from typing import Any, Protocol
from uuid import uuid4

from openai import NOT_GIVEN, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.config import AgentConfig, LLMProvider
from agent_harness.schemas import TokenUsage, ToolCall


class LLMResponse(BaseModel):
    """单次 LLM 调用的结构化返回。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    finish_reason: str | None = None


class LLMClient(Protocol):
    """Agent Loop 依赖的最小大模型客户端协议。"""

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        """向模型发送对话历史与可用工具列表，返回本轮回复或工具调用请求。"""
        ...


def completion_options(config: AgentConfig, output_limit: int | None) -> dict[str, Any]:
    """仅对明确支持该参数的模型关闭思考，工具轮不依赖隐含的推理历史。"""
    options: dict[str, Any] = {}
    if config.provider == LLMProvider.ARK or (
        config.provider == LLMProvider.DEEPSEEK and config.model in {"deepseek-flash", "deepseek-v4-flash"}
    ):
        options["extra_body"] = {"thinking": {"type": "disabled"}}
    if output_limit is not None:
        options["max_tokens"] = output_limit
    return options


def cached_input_tokens(prompt: int, native: int | None, standard: int | None) -> int:
    """字段并存时按原生计数，缺失或超出输入上限按全部未命中估价。"""
    value = standard if native is None else native
    return value if type(value) is int and 0 <= value <= prompt else 0


class OpenAICompatibleLLMClient:
    """基于官方 AsyncOpenAI SDK 的 OpenAI 兼容客户端。"""

    def __init__(
        self,
        config: AgentConfig,
        *,
        request_timeout_sec: float = 60.0,
        max_output_tokens: int | None = None,
    ) -> None:
        self.config = config
        self.max_output_tokens = max_output_tokens if max_output_tokens is not None else config.max_output_tokens
        if self.max_output_tokens is not None:
            if type(self.max_output_tokens) is not int or self.max_output_tokens < 1:
                raise ValueError("单次模型输出上限必须为正整数")
            if config.max_output_tokens is not None and self.max_output_tokens > config.max_output_tokens:
                raise ValueError("客户端输出上限超过运行配置")
        self._client = AsyncOpenAI(
            api_key=config.api_key.get_secret_value(),
            base_url=config.base_url,
            timeout=request_timeout_sec,
            # 关闭 SDK 隐藏重试，避免与外层 call_llm_with_retry 叠加产生 (1+2)*(1+3)=12 次重试风暴
            max_retries=0,
        )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> LLMResponse:
        options = completion_options(self.config, self.max_output_tokens)
        resp = await self._client.chat.completions.create(
            model=self.config.model,
            messages=messages,  # type: ignore[arg-type]
            tools=tools if tools else NOT_GIVEN,  # type: ignore[arg-type]
            temperature=self.config.temperature,
            **options,
        )

        if not resp.choices:
            raise RuntimeError("LLM 返回空 choices 列表，无法继续执行。")

        choice = resp.choices[0]
        message = choice.message
        content = message.content or ""

        parsed_calls: list[ToolCall] = []
        for tc in message.tool_calls or ():
            func = getattr(tc, "function", None)
            if func is None:
                continue
            call_id = tc.id or f"call_{uuid4().hex[:8]}"
            parsed_calls.append(
                ToolCall(
                    id=call_id,
                    name=func.name or "<empty>",
                    arguments_raw=func.arguments or "{}",
                )
            )

        raw_usage = resp.usage
        prompt_tokens = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(raw_usage, "completion_tokens", 0) or 0)
        total_tokens = int(
            getattr(raw_usage, "total_tokens", prompt_tokens + completion_tokens)
            or (prompt_tokens + completion_tokens)
        )
        details = getattr(raw_usage, "prompt_tokens_details", None)
        cached = cached_input_tokens(
            prompt_tokens, getattr(raw_usage, "prompt_cache_hit_tokens", None),
            getattr(details, "cached_tokens", None),
        )
        cost_usd = self.config.estimate_cost_usd(prompt_tokens, completion_tokens, cached)

        return LLMResponse(
            content=content,
            tool_calls=parsed_calls,
            usage=TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
                cached_prompt_tokens=cached,
                cost_cny=self.config.estimate_cost_cny(prompt_tokens, completion_tokens, cached),
                served_model=resp.model,
            ),
            finish_reason=choice.finish_reason,
        )

    async def aclose(self) -> None:
        """关闭底层异步 HTTP 连接池。"""
        await self._client.close()

    async def __aenter__(self) -> OpenAICompatibleLLMClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

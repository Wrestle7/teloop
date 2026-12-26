"""OpenAI 兼容 LLM 通信抽象层。

设计要点：
1. Agent Loop 只依赖极薄的 LLMClient 协议（单方法 chat），不与网络 SDK 硬耦合。
2. OpenAICompatibleLLMClient 统一对接所有 OpenAI Chat Completions 兼容端点，
   并兼容部分自部署模型服务（如 vLLM）偶尔省略 usage 字段的情况。
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Protocol
from uuid import uuid4

from openai import NOT_GIVEN, AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.config import AgentConfig, LLMProvider
from agent_harness.schemas import TokenUsage, ToolCall


_OUTPUT_CAP: ContextVar[int | None] = ContextVar("request_output_cap", default=None)


@contextmanager
def request_output_limit(limit: int | None) -> Iterator[None]:
    """并行只读助手与主循环可以复用同一客户端，不改写共享实例的输出限制。"""
    token = _OUTPUT_CAP.set(limit)
    try:
        yield
    finally:
        _OUTPUT_CAP.reset(token)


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
    cap = _OUTPUT_CAP.get()
    if cap is not None:
        output_limit = min(cap, output_limit) if output_limit is not None else cap
    if output_limit is not None:
        options["max_tokens"] = output_limit
    return options


def cached_input_tokens(prompt: int, native: int | None, standard: int | None) -> int:
    """字段并存时按原生计数，缺失或超出输入上限按全部未命中估价。"""
    value = standard if native is None else native
    return value if type(value) is int and 0 <= value <= prompt else 0


def read_usage(config: AgentConfig, raw: Any, served_model: str | None) -> TokenUsage:
    """缺少提供方计量时保持未报告，不能按计费零元释放预留。"""
    prompt = getattr(raw, "prompt_tokens", None)
    output = getattr(raw, "completion_tokens", None)
    total = getattr(raw, "total_tokens", None)
    if (type(prompt) is not int or type(output) is not int or prompt < 0 or output < 0
            or (total is not None and (type(total) is not int or total != prompt + output))):
        return TokenUsage(reported=False, served_model=served_model)
    details = getattr(raw, "prompt_tokens_details", None)
    cached = cached_input_tokens(
        prompt, getattr(raw, "prompt_cache_hit_tokens", None), getattr(details, "cached_tokens", None),
    )
    return TokenUsage(
        prompt_tokens=prompt, completion_tokens=output, total_tokens=prompt + output,
        cached_prompt_tokens=cached, served_model=served_model,
        cost_usd=config.estimate_cost_usd(prompt, output, cached),
        cost_cny=config.estimate_cost_cny(prompt, output, cached),
    )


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
        self._request_timeout_sec = request_timeout_sec
        self._sdk: AsyncOpenAI | None = None
        self._closed = False

    @property
    def _client(self) -> AsyncOpenAI:
        """首次需要 HTTP 客户端时才创建。构造和发布之间无 await，同一事件循环共享实例。"""
        if self._closed:
            raise RuntimeError("模型客户端已关闭")
        if self._sdk is None:
            if not self.config.has_api_key:
                raise ValueError("缺少有效的模型 API Key，未发送请求")
            self._sdk = AsyncOpenAI(
                api_key=self.config.api_key.get_secret_value(),
                base_url=self.config.base_url,
                timeout=self._request_timeout_sec,
                # 重试由公共账本逐笔控制。
                max_retries=0,
            )
        return self._sdk

    def prepare_request(self) -> None:
        """出站前先完成本地校验。只重放旧响应且重写了 chat 的客户端自行决定是否需要网络。"""
        if type(self).chat is OpenAICompatibleLLMClient.chat:
            _ = self._client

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

        return LLMResponse(
            content=content,
            tool_calls=parsed_calls,
            usage=read_usage(self.config, resp.usage, resp.model),
            finish_reason=choice.finish_reason,
        )

    async def aclose(self) -> None:
        """关闭底层异步 HTTP 连接池。"""
        if self._closed:
            return
        self._closed = True
        if self._sdk is not None:
            await self._sdk.close()

    async def __aenter__(self) -> OpenAICompatibleLLMClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

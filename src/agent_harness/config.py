"""强类型配置加载模块（Pydantic v2 + python-dotenv）。

每个服务使用独立 API Profile，并在运行前由 CLI 进行选择与确认：
1. 使用 SecretStr 保护所有 API Key，防止打印配置或写入日志时意外泄露明文。
2. 环境变量优先于 .env 文件（load_dotenv(override=False)），符合 12-Factor 规范。
3. 所有熔断阈值在启动时即完成强类型校验（Fail-Fast），避免运行时才暴露非法配置。
"""

from __future__ import annotations

import os
from enum import StrEnum
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, SecretStr, SerializerFunctionWrapHandler, model_serializer, model_validator

from agent_harness.closeout import CloseoutConfig


_PLACEHOLDER_KEYS = {
    "",
    "your_personal_deepseek_api_key_here",
    "your_qwen_api_key_here",
    "your_ark_api_key_here",
    "your_siliconflow_api_key_here",
}
_DEEPSEEK_ENDPOINTS = {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
_DEEPSEEK_MODELS = {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro", "deepseek-chat"}
_FLASH_PEAK = (0.30, 1.20, 0.006)
_DEEPSEEK_PEAK = {"deepseek-flash": _FLASH_PEAK, "deepseek-v4-flash": _FLASH_PEAK,
                  "deepseek-v4-pro": (1.32, 3.96, 0.044)}
_PUBLIC_MODEL = re.compile(r"(?:(?:Qwen|deepseek-ai)/)?[a-zA-Z][a-zA-Z0-9_-]*(?:\.[0-9][a-zA-Z0-9_-]*)*")
ModelSource = Literal["profile", "default", "environment", "env_file", "cli", "request"]
PriceSource = Literal["profile", "legacy_default", "official_peak", "configured", "mixed", "fixed", "unknown"]


def _deepseek_rates(endpoint: str, model: str, explicit: dict[str, float]) -> dict:
    """官方端点按同型号的峰值估算。显式费率只覆盖本型号，缺失项单独补全。"""
    defaults = {}
    source: PriceSource = "unknown"
    if endpoint.rstrip("/") in _DEEPSEEK_ENDPOINTS:
        if model == "deepseek-chat":
            defaults = dict(input_price_per_1m_usd=0.27, output_price_per_1m_usd=1.10)
            source = "legacy_default"
        elif model in _DEEPSEEK_PEAK:
            incoming, outgoing, cached = _DEEPSEEK_PEAK[model]
            defaults = dict(input_price_per_1m_usd=incoming, output_price_per_1m_usd=outgoing,
                            cached_input_price_per_1m_usd=cached)
            source = "official_peak"
    if explicit:
        source = "mixed" if defaults.keys() - explicit.keys() else "configured"
    return {**defaults, **explicit, "price_source": source}


def public_model_id(value: object) -> str | None:
    """能力表、实际模型和请求覆盖使用统一的公开 ID 边界，避免回显端点和路径。"""
    if (isinstance(value, str) and len(value) <= 128 and _PUBLIC_MODEL.fullmatch(value)
            and not value.lower().startswith(("sk-", "sk_", "api-", "token-", "bearer-", "localhost"))):
        return value
    return None


class LLMProvider(StrEnum):
    """支持的 LLM API 提供方。"""

    DEEPSEEK = "deepseek"
    QWEN = "qwen"
    ARK = "ark"
    SILICONFLOW = "siliconflow"


class SandboxMode(StrEnum):
    """代码执行隔离沙盒模式：默认 local，可选 docker 容器断网隔离。"""

    LOCAL = "local"
    DOCKER = "docker"


class LLMProfile(BaseModel):
    """单个 OpenAI 兼容模型端点的配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: LLMProvider
    api_key: SecretStr = Field(default=SecretStr(""))
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    # 来源属于诊断信息，不改变模型、定价和旧检查点的执行指纹。
    model_source: ModelSource = Field(default="profile", exclude=True)
    price_source: PriceSource = Field(default="profile", exclude=True)
    input_price_per_1m_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    cached_input_price_per_1m_usd: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    output_price_per_1m_usd: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)

    @property
    def has_api_key(self) -> bool:
        """判断是否已配置非空且非占位符的 API Key。"""
        raw = self.api_key.get_secret_value().strip()
        return raw not in _PLACEHOLDER_KEYS


def _paid_profiles(*, load_keys: bool = False) -> dict[LLMProvider, LLMProfile]:
    """评测使用的两个指定版本，密钥仅发往相应服务的固定地址。"""
    return {
        LLMProvider.ARK: LLMProfile(
            provider=LLMProvider.ARK,
            api_key=SecretStr(os.getenv("ARK_API_KEY", "").strip() if load_keys else ""),
            base_url="https://ark.cn-beijing.volces.com/api/v3",
            model="doubao-seed-2-0-mini-260428",
            model_source="default",
            price_source="fixed",
        ),
        LLMProvider.SILICONFLOW: LLMProfile(
            provider=LLMProvider.SILICONFLOW,
            api_key=SecretStr(os.getenv("SILICONFLOW_API_KEY", "").strip() if load_keys else ""),
            base_url="https://api.siliconflow.cn/v1",
            model="Qwen/Qwen3-30B-A3B-Instruct-2507",
            model_source="default",
            price_source="fixed",
        ),
    }


def _default_profiles() -> dict[LLMProvider, LLMProfile]:
    return {
        **_paid_profiles(),
        LLMProvider.DEEPSEEK: LLMProfile(
            provider=LLMProvider.DEEPSEEK,
            api_key=SecretStr(""),
            base_url="https://api.deepseek.com",
            model="deepseek-chat",
            model_source="default",
            **_deepseek_rates("https://api.deepseek.com", "deepseek-chat", {}),
        ),
        LLMProvider.QWEN: LLMProfile(
            provider=LLMProvider.QWEN,
            api_key=SecretStr(""),
            base_url="http://localhost:8000/v1",
            model="Qwen3.5-122B-A10B",
            model_source="default",
        ),
    }


class AgentConfig(BaseModel):
    """Agent 运行时全局配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: LLMProvider = Field(default=LLMProvider.DEEPSEEK)
    profiles: dict[LLMProvider, LLMProfile] = Field(default_factory=_default_profiles)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)

    # 熔断与自愈阈值
    max_steps: int = Field(default=20, ge=1, le=200)
    max_requests: int | None = Field(default=None, ge=1, le=10_000)
    max_output_tokens: int | None = Field(default=None, ge=1)
    assistant_max_output_tokens: int = Field(default=1024, ge=1)
    input_token_upper_bound: int | None = Field(default=None, ge=1)
    main_cost_reserve_usd: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    max_cost_usd: float = Field(default=0.50, gt=0.0, allow_inf_nan=False)
    # 仅将人民币估算值折算到原有的美元预算，非实时汇率。对照报告直接用人民币。
    budget_cny_per_usd: float = Field(default=7.0, gt=0, allow_inf_nan=False)
    tool_timeout_sec: float = Field(default=30.0, gt=0.0, allow_inf_nan=False)
    max_validation_retries: int = Field(default=3, ge=1, le=10)
    loop_repeat_threshold: int = Field(default=3, ge=2, le=20)

    # 上下文管理（截断与旧输出折叠开关，用于 A/B 对比实验）
    max_tool_output_chars: int = Field(default=8_000, ge=200, le=200_000)
    enable_observation_masking: bool = Field(default=True)
    keep_recent_tool_messages: int = Field(default=2, ge=0, le=20)
    protect_unique_read_files: int = Field(default=6, ge=0, le=20)
    read_window_chars: int = Field(default=0, ge=0, le=200_000)
    retain_observation_chars: int = Field(default=64_000, ge=0, le=500_000)

    # v2 执行计划（Plan）、轻量记忆（Memory）与故障防护配置
    enable_plan_tool: bool = Field(default=True)
    enable_memory: bool = Field(default=True)
    enable_lessons: bool = True
    memory_file: Path = Field(default=Path(".agent_harness/failure_memory.jsonl"))
    max_project_rules_chars: int = Field(default=3_000, ge=200, le=50_000)
    max_memory_lessons: int = Field(default=3, ge=0, le=20)
    memory_tag_pairs: bool = False
    max_memory_lessons_chars: int = Field(default=1_500, ge=200, le=20_000)
    memory_conflict_policy: Literal["annotate", "suppress"] = Field(default="annotate")
    max_tools_per_turn: int = Field(default=12, ge=1, le=100)
    max_trace_tool_content_chars: int = Field(default=4_000, ge=200, le=50_000)
    max_redundant_reads: int = Field(default=3, ge=2, le=20)
    legacy_file_read_count: bool = False
    progress_reminder: bool = True
    closeout: CloseoutConfig = Field(default_factory=CloseoutConfig)
    edit_feedback: Literal["minimal", "preview", "snapshot"] = "preview"
    retrieval: Literal["off", "map", "references", "hybrid", "graph"] = "off"
    explore: bool = False
    explore_evidence: bool = False
    explore_team: bool = False
    review_diff: bool = False
    retrieval_packages_only: bool = False
    skills: bool = False
    match_skills: bool = False

    # 沙盒隔离后端（local 默认零回归 / docker 容器断网与配额隔离）
    sandbox_mode: SandboxMode = Field(default=SandboxMode.LOCAL)
    docker_image: str = Field(default="agent-harness-sandbox:py311", min_length=1)

    # Trace 日志目录
    trace_dir: Path = Field(default=Path("traces"))

    @model_validator(mode="after")
    def _check_exploration(self) -> AgentConfig:
        if self.explore_team and (self.explore or self.explore_evidence):
            raise ValueError("双路探索与原单助手探索互斥")
        return self

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        # 旧检查点、托管恢复和试次清单共用这份表示。关闭时保留已发行版本的指纹。
        data = handler(self)
        if self.enable_lessons:
            data.pop("enable_lessons", None)
        if self.explore_team is False and self.review_diff is False:
            data.pop("explore_team", None)
            data.pop("review_diff", None)
        return data

    @property
    def active_profile(self) -> LLMProfile:
        """返回当前激活提供方的模型配置。"""
        return self.profiles[self.provider]

    @property
    def api_key(self) -> SecretStr:
        return self.active_profile.api_key

    @property
    def base_url(self) -> str:
        return self.active_profile.base_url

    @property
    def model(self) -> str:
        return self.active_profile.model

    @property
    def has_api_key(self) -> bool:
        return self.active_profile.has_api_key

    def with_provider(self, provider: LLMProvider | str) -> AgentConfig:
        """返回一个切换到指定 provider 的新配置副本（保持 frozen 不可变）。"""
        target = LLMProvider(provider)
        if target not in self.profiles:
            raise ValueError("指定提供方没有登记配置")
        return self.model_copy(update={"provider": target})

    def with_model(self, model: str | None, *, source: ModelSource = "cli") -> AgentConfig:
        """只覆盖当前提供方的模型，地址和密钥始终取自原配置。"""
        if model is None:
            return self
        if public_model_id(model) is None:
            raise ValueError("模型 ID 无效，禁止传入服务地址、路径或凭据")
        profile = self.active_profile
        if model == profile.model or self.pricing_mode == "local_zero":
            selected = profile.model_copy(update={"model": model, "model_source": source})
        else:
            # 旧模型的专用费率不能用于新模型。与 from_env 保持同一默认估算范围。
            prices = _deepseek_rates(self.base_url, model, {}) if self.provider == LLMProvider.DEEPSEEK else {}
            selected = LLMProfile(provider=self.provider, api_key=profile.api_key, base_url=profile.base_url,
                                  model=model, model_source=source, **prices)
        return self.model_copy(update={"profiles": {**self.profiles, self.provider: selected}})

    @property
    def request_limit(self) -> int:
        return self.max_requests if self.max_requests is not None else max(25, self.max_steps)

    @property
    def pricing_mode(self) -> Literal["priced", "local_zero", "unknown"]:
        if self.provider in {LLMProvider.ARK, LLMProvider.SILICONFLOW}:
            known = _paid_profiles()[self.provider]
            return "priced" if (self.model, self.base_url) == (known.model, known.base_url) else "unknown"
        profile = self.active_profile
        if not {"input_price_per_1m_usd", "output_price_per_1m_usd"} <= profile.model_fields_set:
            return "unknown"
        if profile.input_price_per_1m_usd and profile.output_price_per_1m_usd:
            return "priced"
        endpoint = urlsplit(profile.base_url)
        if (endpoint.scheme in {"http", "https"} and endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
                and not any((profile.input_price_per_1m_usd, profile.output_price_per_1m_usd,
                             profile.cached_input_price_per_1m_usd))):
            return "local_zero"
        return "unknown"

    @property
    def pricing_digest(self) -> str:
        # 计价公式或分档有变化时递增版本。凭据、服务地址不写入账本。
        info = {
            "version": 1, "mode": self.pricing_mode, "cny_per_usd": self.budget_cny_per_usd,
            "profile": self.active_profile.model_dump(mode="json", exclude={"api_key", "base_url"}),
        }
        return sha256(json.dumps(info, sort_keys=True, allow_nan=False).encode()).hexdigest()

    @property
    def input_bound(self) -> int | None:
        """部署方提供的是含工具及模板的完整输入上界。未知端点不继承同名模型的上下文。"""
        if self.input_token_upper_bound is not None:
            return self.input_token_upper_bound
        if (self.provider == LLMProvider.DEEPSEEK
                and self.base_url.rstrip("/") in _DEEPSEEK_ENDPOINTS and self.model in _DEEPSEEK_MODELS):
            return 1_048_576
        return None

    def estimate_cost_cny(self, prompt_tokens: int, completion_tokens: int, cached: int = 0) -> float | None:
        """指定版本常规在线文本单价，分档依据为本次请求全部输入。"""
        if not 0 <= cached <= prompt_tokens or completion_tokens < 0:
            raise ValueError("Token 用量无效")
        if self.pricing_mode != "priced":
            return None
        if self.provider == LLMProvider.ARK:
            multiplier = 1 if prompt_tokens <= 32 * 1024 else (2 if prompt_tokens <= 128 * 1024 else 4)
            amount = ((prompt_tokens - cached) * 0.20 + cached * 0.04 + completion_tokens * 2) * multiplier
        elif self.provider == LLMProvider.SILICONFLOW:
            amount = prompt_tokens * 0.70 + completion_tokens * 2.80
        else:
            return None
        return round(amount / 1_000_000, 8)

    def estimate_cost_usd(self, prompt_tokens: int, completion_tokens: int, cached: int = 0) -> float:
        """根据当前激活提供方的单价估算单次调用费用（USD）。"""
        cny = self.estimate_cost_cny(prompt_tokens, completion_tokens, cached)
        if cny is not None:
            return round(cny / self.budget_cny_per_usd, 8)
        profile = self.active_profile
        cached_price = profile.cached_input_price_per_1m_usd
        if cached_price is None:
            cached_price = profile.input_price_per_1m_usd
        input_cost = ((prompt_tokens - cached) * profile.input_price_per_1m_usd + cached * cached_price) / 1_000_000
        output_cost = (completion_tokens / 1_000_000) * profile.output_price_per_1m_usd
        return round(input_cost + output_cost, 8)

    @classmethod
    def from_env(
        cls,
        env_file: str | Path | None = ".env",
        provider: LLMProvider | str | None = None,
        sandbox_mode: SandboxMode | str | None = None,
    ) -> AgentConfig:
        """从环境变量与可选 .env 文件构造配置。"""
        configured = {key for key in ("DEEPSEEK_MODEL", "GROUP_MODEL_ID") if key in os.environ}
        if env_file is not None:
            env_path = Path(env_file)
            if env_path.exists():
                load_dotenv(dotenv_path=env_path, override=False)

        def source(key: str) -> ModelSource:
            if key in configured:
                return "environment"
            return "env_file" if key in os.environ else "default"

        raw_provider = provider or os.getenv("AGENT_LLM_PROVIDER", LLMProvider.DEEPSEEK.value)
        selected_provider = LLMProvider(str(raw_provider).strip().lower())

        raw_sandbox = sandbox_mode or os.getenv("AGENT_SANDBOX_MODE", SandboxMode.LOCAL.value)
        selected_sandbox = SandboxMode(str(raw_sandbox).strip().lower())

        cached_price = os.getenv("DEEPSEEK_CACHED_INPUT_PRICE_PER_1M", "").strip()
        max_output = os.getenv("AGENT_MAX_OUTPUT_TOKENS", "").strip()
        input_bound = os.getenv("AGENT_INPUT_TOKEN_UPPER_BOUND", "").strip()
        main_reserve = os.getenv("AGENT_MAIN_COST_RESERVE_USD", "").strip()
        endpoint = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

        def configured_prices(prefix: str) -> dict[str, float]:
            result = {}
            for direction in ("input", "output"):
                field = f"{prefix}_{direction.upper()}_PRICE_PER_1M"
                value = os.getenv(field, "").strip()
                if value:
                    result[f"{direction}_price_per_1m_usd"] = float(value)
            return result

        deepseek_prices = configured_prices("DEEPSEEK")
        if cached_price:
            deepseek_prices["cached_input_price_per_1m_usd"] = float(cached_price)
        qwen_prices = configured_prices("QWEN")

        profiles = {
            **_paid_profiles(load_keys=True),
            LLMProvider.DEEPSEEK: LLMProfile(
                provider=LLMProvider.DEEPSEEK,
                api_key=SecretStr(os.getenv("DEEPSEEK_API_KEY", "")),
                base_url=endpoint,
                model=model,
                model_source=source("DEEPSEEK_MODEL"),
                **_deepseek_rates(endpoint, model, deepseek_prices),
            ),
            LLMProvider.QWEN: LLMProfile(
                provider=LLMProvider.QWEN,
                api_key=SecretStr(os.getenv("QWEN_API_KEY", "")),
                base_url=os.getenv("GROUP_MODEL_BASE_URL", "http://localhost:8000/v1"),
                model=os.getenv("GROUP_MODEL_ID", "Qwen3.5-122B-A10B"),
                model_source=source("GROUP_MODEL_ID"),
                price_source="configured" if qwen_prices else "unknown",
                **qwen_prices,
            ),
        }

        raw_masking = os.getenv("AGENT_ENABLE_OBSERVATION_MASKING", "true").strip().lower()
        enable_masking = raw_masking not in {"0", "false", "no", "off"}

        raw_plan = os.getenv("AGENT_ENABLE_PLAN_TOOL", "true").strip().lower()
        enable_plan_tool = raw_plan not in {"0", "false", "no", "off"}

        raw_memory = os.getenv("AGENT_ENABLE_MEMORY", "true").strip().lower()
        enable_memory = raw_memory not in {"0", "false", "no", "off"}
        enable_lessons = os.getenv("AGENT_ENABLE_LESSONS", "true").strip().lower() not in {"0", "false", "no", "off"}

        return cls(
            provider=selected_provider,
            profiles=profiles,
            temperature=float(os.getenv("AGENT_TEMPERATURE", "0.0")),
            max_steps=int(os.getenv("AGENT_MAX_STEPS", "20")),
            max_requests=int(os.environ["AGENT_MAX_REQUESTS"]) if os.getenv("AGENT_MAX_REQUESTS") else None,
            max_output_tokens=int(max_output) if max_output else None,
            assistant_max_output_tokens=int(os.getenv("AGENT_ASSISTANT_MAX_OUTPUT_TOKENS", "1024")),
            input_token_upper_bound=int(input_bound) if input_bound else None,
            main_cost_reserve_usd=float(main_reserve) if main_reserve else None,
            max_cost_usd=float(os.getenv("AGENT_MAX_COST_USD", "0.50")),
            budget_cny_per_usd=float(os.getenv("AGENT_BUDGET_CNY_PER_USD", "7")),
            tool_timeout_sec=float(os.getenv("AGENT_TOOL_TIMEOUT_SEC", "30")),
            max_validation_retries=int(os.getenv("AGENT_MAX_VALIDATION_RETRIES", "3")),
            loop_repeat_threshold=int(os.getenv("AGENT_LOOP_REPEAT_THRESHOLD", "3")),
            max_tool_output_chars=int(os.getenv("AGENT_MAX_TOOL_OUTPUT_CHARS", "8000")),
            enable_observation_masking=enable_masking,
            keep_recent_tool_messages=int(os.getenv("AGENT_KEEP_RECENT_TOOL_MESSAGES", "2")),
            protect_unique_read_files=int(os.getenv("AGENT_PROTECT_UNIQUE_READ_FILES", "6")),
            retain_observation_chars=int(os.getenv("AGENT_RETAIN_OBSERVATION_CHARS", "64000")),
            enable_plan_tool=enable_plan_tool,
            enable_memory=enable_memory,
            enable_lessons=enable_lessons,
            memory_file=Path(os.getenv("AGENT_MEMORY_FILE", ".agent_harness/failure_memory.jsonl")),
            max_project_rules_chars=int(os.getenv("AGENT_MAX_PROJECT_RULES_CHARS", "3000")),
            max_memory_lessons=int(os.getenv("AGENT_MAX_MEMORY_LESSONS", "3")),
            max_memory_lessons_chars=int(os.getenv("AGENT_MAX_MEMORY_LESSONS_CHARS", "1500")),
            memory_conflict_policy=os.getenv("AGENT_MEMORY_CONFLICT_POLICY", "annotate").strip().lower(),
            max_tools_per_turn=int(os.getenv("AGENT_MAX_TOOLS_PER_TURN", "12")),
            max_trace_tool_content_chars=int(os.getenv("AGENT_MAX_TRACE_TOOL_CONTENT_CHARS", "4000")),
            max_redundant_reads=int(os.getenv("AGENT_MAX_REDUNDANT_READS", "3")),
            sandbox_mode=selected_sandbox,
            docker_image=os.getenv("AGENT_DOCKER_IMAGE", "agent-harness-sandbox:py311").strip()
            or "agent-harness-sandbox:py311",
            trace_dir=Path(os.getenv("AGENT_TRACE_DIR", "traces")),
        )

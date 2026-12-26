"""本地诊断和同机服务共享的配置视图。不读取端点、凭据正文或任务输入。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from agent_harness.config import AgentConfig, LLMProvider, SandboxMode, public_model_id
from agent_harness.runtime.budget import BudgetExceeded, BudgetLedger
from agent_harness.schemas import BudgetState
from agent_harness.tools.permissions import PYTEST_SCOPES


def registered_models(config: AgentConfig, extra: Mapping[str, Sequence[str]] | None = None) -> dict[str, tuple[str, ...]]:
    models = {name.value: [profile.model] if public_model_id(profile.model) else []
              for name, profile in config.profiles.items()}
    for provider, ids in (extra or {}).items():
        if provider not in models or isinstance(ids, str):
            raise ValueError("模型必须登记在已有提供方名下")
        for model in ids:
            if not public_model_id(model):
                raise ValueError("登记模型 ID 无效")
            if model not in models[provider]:
                models[provider].append(model)
    return {k: tuple(v) for k, v in models.items()}


def collaboration(config: AgentConfig, *, configured: bool, sandbox_ready: bool) -> dict:
    """预算只用于预检。实际的工具、差异、自测、授权仍由运行中的节点判定。"""
    ledger = BudgetLedger(config, BudgetState())
    modes = {}
    for flag, node in (("explore", "explorer"), ("explore_team", "explore_a"), ("review_diff", "review")):
        reason = None
        if not configured:
            reason = "model_unavailable"
        elif not sandbox_ready:
            reason = "sandbox_unavailable"
        else:
            try:
                ledger.assistant_admission(node)
            except BudgetExceeded as exc:
                reason = exc.reason
        modes[flag] = {"enabled": getattr(config, flag), "available": reason is None, "reason": reason}
    modes["explore_evidence"] = {**modes["explore"], "enabled": config.explore_evidence}
    available = any(mode["available"] for mode in modes.values())
    return {"available": available, "reason": None if available else modes["review_diff"]["reason"], **modes}


def capabilities(config: AgentConfig, *, docker_ready: bool, custom_transport: bool = False,
                 models: Mapping[str, Sequence[str]] | None = None) -> dict:
    catalog = registered_models(config, models)
    required = config.sandbox_mode == SandboxMode.DOCKER
    sandbox_ready = not required or docker_ready
    providers = []
    for name in LLMProvider:
        profile = config.profiles.get(name)
        current = config.with_provider(name) if profile else config
        model = public_model_id(profile.model) if profile else None
        configured = bool(profile and (profile.has_api_key or custom_transport))
        reason = None
        if not profile:
            reason = "not_registered"
        elif not model:
            reason = "invalid_model"
        elif not configured:
            reason = "missing_key"
        elif not sandbox_ready:
            reason = "sandbox_unavailable"
        choices = catalog.get(name.value, ())
        options = {}
        for choice in choices:
            selected = current if choice == model else current.with_model(choice, source="request")
            options[choice] = {
                "model_source": selected.active_profile.model_source,
                "pricing_mode": selected.pricing_mode,
                "price_source": (selected.active_profile.price_source
                                 if selected.pricing_mode != "unknown" else "unknown"),
                "pricing_digest": selected.pricing_digest,
                "collaboration": collaboration(selected, configured=configured, sandbox_ready=sandbox_ready),
            }
        selected_info = options.get(model)
        providers.append({
            "provider": name.value, "model": model, "models": list(choices),
            "model_source": profile.model_source if profile else None,
            "configured": configured, "available": reason is None, "reason": reason,
            "pricing_mode": current.pricing_mode if profile else "unknown",
            "price_source": profile.price_source if profile and current.pricing_mode != "unknown" else "unknown",
            "pricing_digest": current.pricing_digest if profile else None,
            "model_options": options,
            "model_pricing": {choice: info["pricing_mode"] for choice, info in options.items()},
            "sandbox_required": "docker" if required else None,
            "collaboration": (selected_info["collaboration"] if selected_info else
                              collaboration(current, configured=False, sandbox_ready=sandbox_ready)),
        })
    return {
        "providers": providers, "default_provider": config.provider.value,
        "sandbox_modes": ["docker"] if required else ["local", "docker"],
        "default_sandbox_mode": config.sandbox_mode.value,
        "defaults": {"enable_masking": config.enable_observation_masking, "enable_plan": config.enable_plan_tool,
                     "enable_memory": config.enable_memory, "enable_lessons": config.enable_lessons},
        "limits": {"max_steps": config.max_steps, "max_requests": config.request_limit,
                   "max_cost_usd": config.max_cost_usd, "max_output_tokens": config.max_output_tokens},
        "docker": {"available": docker_ready, "reason": None if docker_ready else "容器引擎或指定镜像不可用"},
        "mcp": {"available": True, "read_only": True},
        "memory": {"available": True, "enabled": config.enable_memory,
                   "review_available": False, "conflict_policy": config.memory_conflict_policy,
                   "lessons_enabled": config.enable_memory and config.enable_lessons},
        "closeout": {**config.closeout.model_dump(mode="json", exclude={"requirements"}),
                     "requirements_count": len(config.closeout.requirements)},
        "collaboration": next(p["collaboration"] for p in providers if p["provider"] == config.provider.value),
        "pytest_scopes": sorted(PYTEST_SCOPES),
    }

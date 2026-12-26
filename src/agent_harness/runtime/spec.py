"""入口配置经重新校验后生成不可变的单次运行快照。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agent_harness.config import AgentConfig, LLMProfile, SandboxMode

if TYPE_CHECKING:
    from agent_harness.tools.mcp_catalog import MCPServer


RunSource = Literal["cli", "eval", "web", "managed"]
_REQUEST_FIELDS = frozenset({
    "provider", "sandbox_mode", "max_steps", "enable_observation_masking",
    "enable_plan_tool", "enable_memory",
})
COLLABORATION_FIELDS = ("explore", "explore_evidence", "explore_team", "review_diff")


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode("utf-8")).hexdigest()


def validated_config(config: AgentConfig, overrides: Mapping[str, Any] | None = None) -> AgentConfig:
    """重新校验 model_copy(update=...) 未校验的字段和嵌套模型。"""
    def dump(source: AgentConfig) -> dict:
        values = source.model_dump(mode="python", warnings=False)
        # 缺失费率不能在嵌套重校验后变成“用户明确配置为零”。
        if isinstance(source.profiles, Mapping):
            values["profiles"] = {
                provider: {**p.model_dump(mode="python", exclude_unset=True, warnings=False),
                           "model_source": p.model_source, "price_source": p.price_source}
                if isinstance(p, LLMProfile) else p for provider, p in source.profiles.items()
            }
        return values

    values = dump(config)
    values.update(overrides or {})
    merged = AgentConfig.model_validate(values)
    if overrides:
        # 覆盖值自身也可能是通过 model_copy 得到的嵌套模型。
        merged = AgentConfig.model_validate(dump(merged))
    if merged.provider not in merged.profiles or any(k != v.provider for k, v in merged.profiles.items()):
        raise ValueError("模型提供方和配置不匹配")
    return merged


@dataclass(frozen=True, slots=True, kw_only=True)
class RunSpec:
    """只由受信任的入口创建，HTTP 请求不能提供配置对象或路径型输出选项。"""

    source: RunSource
    repo: Path = field(repr=False)
    task: str = field(repr=False)
    repo_label: str = field(repr=False)
    run_id: str | None
    use_mcp: bool
    development: bool
    auto_approve_pytest: bool
    allow_commands: bool
    out_patch: Path | None = field(repr=False)
    show_diff: bool
    checkpoint_path: Path | None = field(repr=False)
    resume: bool
    memory_path: Path = field(repr=False)
    _settings: str = field(repr=False)
    _profiles: tuple[LLMProfile, ...] = field(repr=False)
    mcp_servers: tuple[MCPServer, ...] = field(default=(), repr=False)

    @classmethod
    def create(
        cls, *, source: RunSource, repo: str | Path, task: str, config: AgentConfig,
        run_id: str | None = None, repo_label: str | None = None,
        use_mcp: bool = False, development: bool = False, auto_approve_pytest: bool = False,
        allow_commands: bool = False, out_patch: Path | None = None, show_diff: bool = False,
        checkpoint_path: Path | None = None, resume: bool = False,
        overrides: Mapping[str, Any] | None = None,
        mcp_servers: tuple[MCPServer, ...] = (),
    ) -> RunSpec:
        base = validated_config(config)
        remote = source in {"web", "managed"}
        allowed = _REQUEST_FIELDS.union(COLLABORATION_FIELDS, {"enable_lessons"}) if source == "managed" else _REQUEST_FIELDS
        if remote and set(overrides or {}) - allowed:
            raise ValueError("请求包含服务不允许覆盖的配置")
        cfg = validated_config(base, overrides)
        if remote:
            if cfg.max_steps > base.max_steps:
                raise ValueError("max_steps 超过服务上限")
            if base.sandbox_mode == SandboxMode.DOCKER and cfg.sandbox_mode != SandboxMode.DOCKER:
                raise ValueError("服务要求使用 Docker 沙盒")
        if source not in {"cli", "web", "eval", "managed"}:
            raise ValueError("未知运行入口")
        if not task.strip():
            raise ValueError("运行任务不能为空")
        if run_id is not None and (not run_id.strip() or run_id in {".", ".."}
                                   or any(c in run_id for c in ("/", "\\", ":", "\0"))):
            raise ValueError("运行 ID 不能包含路径")
        if source in {"eval", "web"} and development:
            raise ValueError("评测与 v1 服务只允许保护测试的运行模式")
        if source != "cli" and (out_patch is not None or show_diff):
            raise ValueError("只有本地单机 CLI 接受输出路径")
        if source not in {"cli", "managed"} and (checkpoint_path is not None or resume):
            raise ValueError("此运行入口不能使用检查点")
        if resume and checkpoint_path is None:
            raise ValueError("续跑需要检查点路径")
        if allow_commands and not (development and auto_approve_pytest and cfg.sandbox_mode == SandboxMode.DOCKER):
            raise ValueError("自动执行受控命令需要开发模式、Docker 和自动批准测试")
        if (cfg.explore or cfg.explore_evidence) and cfg.max_steps < 3:
            raise ValueError("探索至少需要 3 步总预算")
        root = Path(repo).resolve()
        if mcp_servers:
            from agent_harness.tools.mcp_catalog import MCPServer

            if source not in {"cli", "managed"}:
                raise ValueError("外部 MCP 只允许通过本地运行或托管任务登记")
            mcp_servers = tuple(MCPServer.model_validate(s.model_dump(mode="python")) for s in mcp_servers)
            if len({s.id for s in mcp_servers}) != len(mcp_servers):
                raise ValueError("MCP 服务编号重复")
        # 保留 memory_file 的旧检查点表示，真正的读取位置在接单时固定。
        settings = cfg.model_dump(mode="json", exclude={"profiles"})
        settings["trace_dir"] = str(cfg.trace_dir.absolute())
        return cls(
            source=source, repo=root, repo_label=repo_label or root.name, task=task, run_id=run_id,
            mcp_servers=mcp_servers,
            use_mcp=use_mcp, development=development, auto_approve_pytest=auto_approve_pytest,
            allow_commands=allow_commands, out_patch=out_patch.absolute() if out_patch else None, show_diff=show_diff,
            checkpoint_path=checkpoint_path.absolute() if checkpoint_path else None, resume=resume,
            memory_path=cfg.memory_file.resolve(),
            _settings=json.dumps(settings, allow_nan=False, ensure_ascii=False),
            _profiles=tuple(p.model_copy(deep=True) for p in cfg.profiles.values()),
        )

    @property
    def config(self) -> AgentConfig:
        # Pydantic 的 frozen 只保护字段赋值。每次取出独立的 profiles，密钥不进 JSON。
        profiles = {p.provider: p.model_copy(deep=True) for p in self._profiles}
        return AgentConfig.model_validate({**json.loads(self._settings), "profiles": profiles})

    def public_config(self) -> dict[str, Any]:
        """公开事件只记录可复核的配置，需求原文、路径、密钥与服务地址不外发。"""
        cfg = self.config
        public = cfg.model_dump(mode="json", exclude={"profiles", "trace_dir", "memory_file", "closeout"})
        checks = cfg.closeout.checklist(self.task)
        public.update(
            source=self.source, mode="dev" if self.development else "eval",
            model=cfg.model, use_mcp=self.use_mcp,
            auto_approve_pytest=self.auto_approve_pytest, allow_commands=self.allow_commands,
            closeout=cfg.closeout.model_dump(mode="json", exclude={"requirements"}),
            requirements_count=len(checks),
            requirements_digest=_digest([item.model_dump(mode="json") for item in checks]),
            pricing_digest=cfg.pricing_digest, pricing_mode=cfg.pricing_mode,
            request_limit=cfg.request_limit, effective_input_bound=cfg.input_bound,
        )
        if self.mcp_servers:
            public["mcp_servers"] = [s.id for s in self.mcp_servers]
        return public

    @property
    def binding_digest(self) -> str:
        # 运行尝试 ID、密钥和产物输出位置可变化。工作副本字节由检查点单独绑定。
        config = self.config
        binding = {
            "repo": str(self.repo), "repo_label": self.repo_label, "task": self.task,
            "effective": self.public_config(), "memory_file": str(self.memory_path),
            "profile": config.active_profile.model_dump(mode="json", exclude={"api_key"}),
        }
        if self.mcp_servers:
            binding["mcp_servers"] = [s.model_dump(mode="json") for s in self.mcp_servers]
        return _digest(binding)

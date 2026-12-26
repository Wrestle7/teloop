"""用现有题库、模型配置和已归档用量验证运行边界。"""

from contextlib import chdir
from decimal import Decimal
import json
from pathlib import Path

from dotenv import dotenv_values
import pytest

from agent_harness.cli import build_cli_spec, build_parser, main
from agent_harness.config import AgentConfig, LLMProvider
from agent_harness.loop.llm import cached_input_tokens, completion_options
from agent_harness.runtime import ControlState, open_run, validated_config
from agent_harness.schemas import TokenUsage


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "benchmarks" / "task_02_ini_parser"
PROMPT = json.loads((REPO / "task.json").read_text(encoding="utf8"))["prompt"]


async def test_relative_settings_are_bound_before_the_context_changes(tmp_path):
    cfg = AgentConfig()
    spec = build_cli_spec(cfg, REPO, PROMPT)
    digest = spec.binding_digest
    assert spec.memory_path == cfg.memory_file.resolve()
    assert spec.config.trace_dir == cfg.trace_dir.absolute()
    # 历史检查点哈希包含原始 memory_file。
    assert spec.config.memory_file == cfg.memory_file
    with chdir(tmp_path):
        assert spec.binding_digest == digest
        assert spec.memory_path != cfg.memory_file.resolve()
        async with open_run(spec) as session:
            assert session.outcome.stop_reason is None
            assert session.memory_bundle is not None
        assert session.outcome.control == ControlState.INTERRUPTED
    assert build_cli_spec(cfg, REPO, PROMPT, auto_approve_pytest=True).binding_digest != digest


def test_new_install_flash_and_legacy_model_options():
    config = AgentConfig()
    assert completion_options(config, None) == {}
    flash = dotenv_values(ROOT / ".env.example")["DEEPSEEK_MODEL"]
    profiles = dict(config.profiles)
    profiles[config.provider] = config.active_profile.model_copy(update={"model": flash})
    selected = validated_config(config, {"profiles": profiles})
    assert completion_options(selected, None)["extra_body"]["thinking"]["type"] == "disabled"
    assert completion_options(selected.with_provider(LLMProvider.QWEN), None) == {}
    assert completion_options(selected.with_provider(LLMProvider.ARK), None)["extra_body"]["thinking"]["type"] == "disabled"


@pytest.mark.parametrize("command", [["run", "--repo", str(REPO), "--task", PROMPT], ["eval"]])
def test_cli_and_eval_share_output_limit(command):
    args = build_parser().parse_args([*command, "--max-output-tokens", "256"])
    config = AgentConfig(max_output_tokens=args.max_output_tokens)
    assert completion_options(config, config.max_output_tokens)["max_tokens"] == 256
    with pytest.raises(SystemExit) as exc:
        main([*command, "--max-output-tokens", "0"])
    assert exc.value.code == 2


def test_cache_pricing_on_recorded_usage():
    data = ROOT / "benchmarks_real" / "results" / "20261215-closeout" / "qwen.json"
    archived = json.loads(data.read_text(encoding="utf8"))["empty"]
    assert archived
    legacy = AgentConfig()
    # 使用归档中的实际 token 数对比两种计价规则，不改写归档的原始费用。
    profiles = dict(legacy.profiles)
    profiles[legacy.provider] = legacy.active_profile.model_copy(update={
        "input_price_per_1m_usd": 0.15, "cached_input_price_per_1m_usd": 0.003,
        "output_price_per_1m_usd": 0.60,
    })
    metered = validated_config(legacy, {"profiles": profiles})
    for row in archived:
        usage = TokenUsage.model_validate(row["response"]["usage"])
        p, c, out = usage.prompt_tokens, usage.cached_prompt_tokens, usage.completion_tokens
        assert cached_input_tokens(p, c, c) == cached_input_tokens(p, None, c) == c
        assert cached_input_tokens(p, None, None) == 0
        assert cached_input_tokens(p, usage.total_tokens, None) == 0
        assert legacy.estimate_cost_usd(p, out, c) == legacy.estimate_cost_usd(p, out)
        amount = (p - c) * Decimal("0.15") + c * Decimal("0.003") + out * Decimal("0.60")
        assert metered.estimate_cost_usd(p, out, c) == float(round(amount / 1_000_000, 8))
        assert metered.estimate_cost_usd(p, out, c) <= metered.estimate_cost_usd(p, out)


def test_invalid_profile_cannot_bypass_validation_with_model_copy():
    cfg = AgentConfig()
    cfg.profiles[cfg.provider] = cfg.active_profile.model_copy(update={"input_price_per_1m_usd": float("inf")})
    with pytest.raises(ValueError):
        build_cli_spec(cfg, REPO, PROMPT)
    with pytest.raises(ValueError):
        validated_config(AgentConfig(), {"profiles": cfg.profiles})

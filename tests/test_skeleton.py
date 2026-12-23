"""W1 第一步：项目骨架、双 API 强类型配置、核心契约、JSONL Trace 与 CLI 确认单测。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_harness.cli import main as cli_main
from agent_harness.cli import select_and_confirm_provider
from agent_harness.config import AgentConfig, LLMProvider
from agent_harness.schemas import (
    BudgetState,
    RunSummary,
    StopReason,
    TokenUsage,
    ToolCall,
    ToolResult,
)
from agent_harness.trace import JsonlTraceWriter, read_trace


def test_config_loads_dual_providers_and_masks_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "AGENT_LLM_PROVIDER=qwen",
                "DEEPSEEK_API_KEY=sk-ds-secret-123",
                "GROUP_MODEL_BASE_URL=http://127.0.0.1:8022/v1",
                "GROUP_MODEL_ID=Qwen3.5-122B-A10B",
                "QWEN_API_KEY=sk-qwen-secret-456",
                "AGENT_MAX_STEPS=15",
                "AGENT_MAX_COST_USD=0.80",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    for var in (
        "AGENT_LLM_PROVIDER",
        "DEEPSEEK_API_KEY",
        "GROUP_MODEL_BASE_URL",
        "GROUP_MODEL_ID",
        "QWEN_API_KEY",
        "AGENT_MAX_STEPS",
        "AGENT_MAX_COST_USD",
    ):
        monkeypatch.delenv(var, raising=False)

    cfg = AgentConfig.from_env(env_file=env_file)
    assert cfg.provider == LLMProvider.QWEN
    assert cfg.model == "Qwen3.5-122B-A10B"
    assert cfg.base_url == "http://127.0.0.1:8022/v1"
    assert cfg.has_api_key is True
    assert cfg.max_steps == 15
    assert cfg.max_cost_usd == pytest.approx(0.80)

    # 切换到 deepseek 后保持不可变副本，且配置正确切换
    ds_cfg = cfg.with_provider(LLMProvider.DEEPSEEK)
    assert ds_cfg.provider == LLMProvider.DEEPSEEK
    assert ds_cfg.model == "deepseek-chat"
    assert ds_cfg.has_api_key is True
    assert cfg.provider == LLMProvider.QWEN  # 原对象未被修改

    # 确认两个 Key 都不会在 str()/repr() 中泄露明文
    for secret in ("sk-ds-secret-123", "sk-qwen-secret-456"):
        assert secret not in repr(cfg)
        assert secret not in str(cfg)


def test_config_rejects_invalid_guardrails() -> None:
    with pytest.raises(ValidationError):
        AgentConfig(max_steps=0)

    with pytest.raises(ValidationError):
        AgentConfig(max_cost_usd=-0.1)

    with pytest.raises(ValidationError):
        AgentConfig(unknown_field="should_fail")  # type: ignore[call-arg]


def test_budget_state_accumulates_token_usage_and_cost() -> None:
    cfg = AgentConfig(provider=LLMProvider.DEEPSEEK)
    budget = BudgetState()

    cost = cfg.estimate_cost_usd(prompt_tokens=100_000, completion_tokens=10_000)
    usage = TokenUsage(
        prompt_tokens=100_000,
        completion_tokens=10_000,
        total_tokens=110_000,
        cost_usd=cost,
    )
    budget.record_usage(usage)

    assert budget.total_tokens == 110_000
    assert budget.total_cost_usd == pytest.approx(0.038, abs=1e-6)


def test_schemas_and_jsonl_trace_roundtrip(tmp_path: Path) -> None:
    writer = JsonlTraceWriter(trace_dir=tmp_path, run_id="run-smoke-001")
    call = ToolCall(id="call_1", name="read_file", arguments_raw='{"path": "app.py"}')
    result = ToolResult(
        tool_call_id="call_1",
        name="read_file",
        ok=True,
        content="print('hello')",
        duration_ms=12.5,
    )

    writer.write_event(step=1, event_type="tool_call", payload=call.model_dump())
    writer.write_event(step=1, event_type="tool_result", payload=result.model_dump())

    events = read_trace(writer.path)
    assert len(events) == 2
    assert events[0].event_type == "tool_call"
    assert events[0].payload["name"] == "read_file"
    assert events[1].event_type == "tool_result"
    assert events[1].payload["ok"] is True

    summary = RunSummary(
        run_id="run-smoke-001",
        stop_reason=StopReason.COMPLETED,
        final_answer="fixed",
        trace_path=str(writer.path),
    )
    assert summary.stop_reason == StopReason.COMPLETED


def test_select_and_confirm_provider_interactive() -> None:
    cfg = AgentConfig(provider=LLMProvider.DEEPSEEK)

    # 模拟用户输入 "2" 选择 qwen，并输入 "y" 确认
    answers = iter(["2", "y"])
    confirmed = select_and_confirm_provider(cfg, input_fn=lambda _: next(answers))
    assert confirmed is not None
    assert confirmed.provider == LLMProvider.QWEN

    # 模拟用户取消确认
    cancel_answers = iter(["1", "n"])
    cancelled = select_and_confirm_provider(cfg, input_fn=lambda _: next(cancel_answers))
    assert cancelled is None


def test_cli_doctor_runs_cleanly(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    missing_env = tmp_path / "nonexistent.env"
    exit_code = cli_main(["--env-file", str(missing_env), "doctor"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "teloop" in captured.out
    assert "deepseek" in captured.out
    assert "qwen" in captured.out
    assert "Status:        OK" in captured.out

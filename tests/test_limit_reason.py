"""强制在模型发出前拒绝准入，核对公开原因、审批、续验和历史统计。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent_harness.cli import main
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import TrialResult, render_markdown_report, run_eval_suite
from agent_harness.loop import OpenAICompatibleLLMClient
from agent_harness.loop.checkpoint import load_snapshot
from agent_harness.managed_client import ManagedClient
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.budget import BudgetExceeded, BudgetLedger
from agent_harness.schemas import BudgetState, LimitReason, StopReason
from agent_harness.server import create_app
from tests.test_checkpoint_v2 import TASK
from tests.test_managed_cli import execute
from tests.test_managed_service import await_approval
from tests.test_v2_api import listen


async def test_guard_saved_before_approval_resumes_only_the_real_public_check(tmp_path, capsys):
    # 单笔保守上界超过总预算。无任何凭据，真实客户端没有机会初始化 SDK。
    cfg = AgentConfig(max_cost_usd=.00001, max_output_tokens=64, trace_dir=tmp_path / "traces")
    options = dict(base_config=cfg, registered_repos={TASK.task_id: TASK.repo_path}, db_path=tmp_path / "history.db",
                   llm_factory=OpenAICompatibleLLMClient, poll_interval_sec=.02)
    app = create_app(**options)
    async with listen(app) as url:
        owner, store = app.state.access.owner_id, app.state.run_store
        with ManagedClient(url, app.state.access.credential_path) as client:
            initial = await execute(client, "create", "--repo", TASK.task_id, "--task", TASK.prompt,
                                    "--key", "cost", "--completion-hint", "--explore-team", "--review-diff")
            run = initial["run_id"]
            first_id, _ = await await_approval(store, owner, run)
            path = app.state.managed_service.checkpoint_path(run)
            saved = load_snapshot(path)
            assert saved.cursor.guard_stop == "max_cost" and saved.cursor.limit_reason == "cost_limit"
            assert saved.in_flight is None and not saved.ledger["records"] and not saved.budget.physical_requests
            async with asyncio.timeout(10):
                while (await execute(client, "status", run))["limit_reason"] is None:
                    await asyncio.sleep(.03)
            assert (await execute(client, "list"))[0]["limit_reason"] == "cost_limit"

    app = create_app(**options)
    async with listen(app) as url:
        with ManagedClient(url, app.state.access.credential_path) as client:
            old = await execute(client, "status", run)
            assert old["status"] == "interrupted" and old["limit_reason"] == "cost_limit"
            child = await execute(client, "resume", run, "--key", "finish",
                                  "--state-version", str(old["state_version"]))
            new = child["run_id"]
            second_id, version = await await_approval(app.state.run_store, owner, new)
            assert second_id != first_id
            await execute(client, "decide", new, "--generation", "2", "--approval-id", second_id,
                          "--state-version", str(version), "--allow")
            events = await asyncio.to_thread(lambda: list(client.watch(new)))
            detail = await execute(client, "status", new)
            assert detail["status"] == "finished" and detail["stop_reason"] == "max_cost"
            assert detail["limit_reason"] == "cost_limit" and not detail["usage"]
            assert [i["limit_reason"] for i in detail["attempts"]] == ["cost_limit", "cost_limit"]
            assert detail["verification"]["public"] == "failed"  # 未修复的真实 INI 题
            main_node = next(node for node in detail["nodes"] if node["node_id"] == "main")
            assert (main_node["status"], main_node["reason"]) == ("completed", "cost_limit")
            assert sum(e["event_type"] == "public_check" for e in events) == 1
            assert not any(e["event_type"] in {"llm_request", "request_reserved", "guardrail_triggered"}
                           for e in events)
            finished, = [e for e in events if e["event_type"] == "run_finished"]
            assert finished["payload"]["limit_reason"] == "cost_limit"
            terminal = load_snapshot(path)
            assert terminal.cursor.limit_reason == "cost_limit" and not terminal.budget.physical_requests
            await app.state.run_store.trim_events(owner, new, through=detail["last_seq"])
            assert (await execute(client, "list"))[0]["limit_reason"] == "cost_limit"
    assert main(["export-patch", "--checkpoint", str(path)]) == 0
    text = capsys.readouterr().out
    assert "max_cost" in text and "限额明细 cost_limit" in text


async def test_single_input_limit_keeps_original_stop_and_does_not_send(tmp_path):
    cfg = AgentConfig(input_token_upper_bound=1, max_output_tokens=64, trace_dir=tmp_path / "trace")
    path = tmp_path / "checkpoint"
    spec = RunSpec.create(source="cli", repo=TASK.repo_path, task=TASK.prompt, config=cfg, checkpoint_path=path)
    async with open_run(spec) as session:
        result = await session.run()
    assert result.stop_reason == StopReason.MAX_COST and result.summary.limit_reason == "input_too_large"
    assert result.summary.budget.physical_requests == result.summary.budget.total_tokens == 0
    assert load_snapshot(path).cursor.limit_reason == "input_too_large"
    trace = Path(result.summary.trace_path)
    events = [json.loads(line) for line in trace.read_text(encoding="utf8").splitlines()]
    guard, = [e for e in events if e["event_type"] == "guardrail_triggered"]
    assert guard["payload"]["reason"] == guard["payload"]["limit_reason"] == "input_too_large"


async def test_ledger_distinguishes_physical_slots_preconditions_and_reserves():
    messages = [{"role": "user", "content": TASK.prompt}]
    ledger = BudgetLedger(AgentConfig(max_requests=1), BudgetState())
    held = await ledger.reserve("main", 1, messages, [])
    with pytest.raises(BudgetExceeded) as physical:
        await ledger.reserve("main", 2, messages, [])
    assert physical.value.reason is LimitReason.REQUEST_LIMIT
    await ledger.abandon(held.request_id)
    assert not ledger.budget.physical_requests and not ledger.budget.reserved_cost_usd
    with pytest.raises(BudgetExceeded) as node:
        await ledger.reserve("review", 2, messages, [])
    assert node.value.reason is LimitReason.NODE_STEP_LIMIT
    for config, reason in (
        (AgentConfig(max_steps=2), "step_limit"),
        (AgentConfig().with_provider("qwen"), "unknown_price"),
        (AgentConfig().with_provider("ark"), "unknown_input_bound"),
        (AgentConfig(max_cost_usd=.35).with_model("deepseek-flash"), "main_reserve"),
    ):
        guard = BudgetLedger(config, BudgetState())
        with pytest.raises(BudgetExceeded) as blocked:
            guard.assistant_admission("review")
        assert blocked.value.reason == reason and not guard.snapshot()["records"]


async def test_eval_detail_preserves_legacy_groups_and_omits_absent_fields(tmp_path):
    original = TASK.repo_path.parents[1] / "benchmarks_real/results/20261215-closeout/ark.json"
    archive = json.loads(original.read_text(encoding="utf8"))
    for entry in archive["entries"]:
        old = TrialResult.model_validate(entry["trial"])
        assert old.limit_reason is None and "limit_reason" not in json.loads(old.model_dump_json())
    config = AgentConfig(input_token_upper_bound=1, max_output_tokens=64)
    report = await run_eval_suite(config=config, tasks=[TASK], repeats=1, output_dir=tmp_path)
    trial, = report.trials
    assert trial.limit_reason == "input_too_large" and trial.stop_reason == "max_cost"
    assert report.variants[0].stop_reason_counts == {"max_cost": 1}
    assert trial.budget.physical_requests == trial.total_tokens == 0
    assert TrialResult.model_validate_json(trial.model_dump_json()) == trial
    assert "INPUT_TOO_LARGE" in render_markdown_report(report)

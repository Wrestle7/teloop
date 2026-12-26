"""用已归档的真实模型响应离线回放结算。测试不连接模型或构造模型响应。"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path

import pytest

from agent_harness.config import AgentConfig, LLMProvider
from agent_harness.loop.llm import LLMResponse, completion_options, read_usage, request_output_limit
from agent_harness.runtime import validated_config
from agent_harness.runtime.budget import (
    BudgetExceeded, BudgetLedger, LedgerPersistenceError, ModelRequestPool, RequestUncertain,
)
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.schemas import BudgetState
from agent_harness.tools import create_builtin_registry


ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "benchmarks/task_01_rate_limiter"
PROMPT = json.loads((TASK / "task.json").read_text(encoding="utf8"))["prompt"]
MESSAGES = [{"role": "user", "content": PROMPT}]


@pytest.fixture(scope="module")
def archived():
    path = ROOT / "benchmarks_real/results/20261215-closeout/qwen.json"
    archive = json.loads(path.read_text(encoding="utf8"))
    rows = archive["empty"]
    assert len(rows) > 1
    for row in rows:
        body = json.dumps(row["response"], ensure_ascii=False, separators=(",", ":"))
        assert sha256(body.encode()).hexdigest() == row["digest"]
    return [LLMResponse.model_validate(row["response"]) for row in rows]


def configured(**settings):
    options = dict(provider="siliconflow", input_token_upper_bound=32_768, max_output_tokens=2048)
    return AgentConfig(**{**options, **settings})


async def test_two_assistants_compete_before_spending():
    base = configured()
    amount = base.estimate_cost_usd(base.input_bound, base.assistant_max_output_tokens)
    config = configured(max_cost_usd=round(1.6 * amount, 8))
    budget = BudgetState()
    ledger = BudgetLedger(config, budget)
    rendezvous = asyncio.Barrier(2)

    async def compete(node):
        await rendezvous.wait()
        return await ledger.reserve(node, 1, MESSAGES, [])

    results = await asyncio.gather(compete("implementation"), compete("tests"), return_exceptions=True)
    assert sum(isinstance(x, BudgetExceeded) for x in results) == 1
    assert len(ledger.snapshot()["records"]) == 1
    assert budget.steps_used == 1 and budget.physical_requests == 0
    assert budget.reserved_cost_usd == amount and budget.total_cost_usd == 0
    winner = next(r for r in results if not isinstance(r, Exception))
    await ledger.abandon(winner.request_id)
    assert budget.reserved_cost_usd == 0


async def test_sent_response_and_duplicate_settlement_survive_real_file_roundtrip(tmp_path, archived):
    config = configured()
    budget = BudgetState(steps_used=1)
    phases = []

    def persist(node, step, phase, response):
        phases.append(phase)
        payload = {"budget": budget.model_dump(mode="json"), "ledger": ledger.snapshot()}
        (tmp_path / (phase + ".json")).write_text(json.dumps(payload), encoding="utf8")

    ledger = BudgetLedger(config, budget, persist=persist)
    entry = await ledger.reserve("main", 1, MESSAGES, [])
    await ledger.mark_sent(entry.request_id)
    assert await ledger.settle(entry.request_id, archived[0])
    assert not await ledger.settle(entry.request_id, archived[0])
    assert phases == ["reserved", "sent", "settled"]
    with pytest.raises(ValueError, match="不同"):
        await ledger.settle(entry.request_id, archived[1])

    def recover(phase, **kwargs):
        saved = json.loads((tmp_path / (phase + ".json")).read_text(encoding="utf8"))
        return BudgetLedger(config, BudgetState.model_validate(saved["budget"]), snapshot=saved["ledger"], **kwargs)

    before = recover("reserved")
    assert not before.unresolved and before.budget.physical_requests == before.budget.reserved_cost_usd == 0
    lost = recover("sent")
    assert lost.unresolved == (entry.request_id,) == lost.budget.unknown_request_ids
    assert lost.budget.reserved_cost_usd == entry.reserve_usd and lost.budget.physical_requests == 1
    with pytest.raises(RequestUncertain) as failure:
        await lost.reserve("main", 1, MESSAGES, [])
    assert failure.value.request_id == entry.request_id
    assert failure.value.budget.reserved_cost_usd == entry.reserve_usd
    approved = recover("sent", retry_request=entry.request_id)
    again = await approved.reserve("main", 1, MESSAGES, [])
    assert again.retry_of == entry.request_id and again.attempt == 2
    assert again.step == entry.step and again.request_id != entry.request_id
    await approved.mark_sent(again.request_id)
    assert approved.budget.reserved_cost_usd == round(2 * entry.reserve_usd, 8)
    assert approved.budget.physical_requests == 2 and approved.budget.delta_requests == 1
    assert not approved.unresolved and approved.budget.unknown_requests == 1

    ready = recover("settled")
    assert not ready.unresolved and ready.budget.reserved_cost_usd == 0
    result = await ready.reserve("main", 1, MESSAGES, [])
    assert result.response == archived[0] and not await ready.settle(entry.request_id, archived[0])
    usage = archived[0].usage
    assert ready.budget.total_tokens == usage.total_tokens
    assert ready.budget.cached_prompt_tokens == usage.cached_prompt_tokens
    assert ready.budget.total_cost_usd == usage.cost_usd and ready.budget.total_cost_cny == usage.cost_cny
    assert ready.budget.delta_tokens == ready.budget.delta_requests == ready.budget.delta_cost_usd == 0
    next_entry = await ready.reserve("main", 2, MESSAGES, [])
    await ready.mark_sent(next_entry.request_id)
    await ready.settle(next_entry.request_id, archived[1])
    assert ready.budget.delta_tokens == archived[1].usage.total_tokens
    assert ready.budget.total_tokens == usage.total_tokens + archived[1].usage.total_tokens
    assert ready.budget.delta_cost_usd == archived[1].usage.cost_usd
    assert ready.budget.total_cost_usd == round(usage.cost_usd + archived[1].usage.cost_usd, 8)
    with pytest.raises(ValueError, match="计价配置"):
        BudgetLedger(configured(budget_cny_per_usd=8), budget, snapshot=ledger.snapshot())


async def test_physical_limit_counts_retries_but_does_not_consume_another_logical_step():
    assert AgentConfig(max_steps=50).request_limit == 50
    assert AgentConfig(max_steps=50, max_requests=25).request_limit == 25
    budget = BudgetState(steps_used=1)
    ledger = BudgetLedger(configured(max_requests=2), budget)
    for count in (1, 2):
        request = await ledger.reserve("main", 1, MESSAGES, [])
        assert request.attempt == count
        await ledger.mark_sent(request.request_id)
        await ledger.abandon(request.request_id, confirmed_unbilled=True)
        assert budget.physical_requests == count and budget.reserved_cost_usd == 0
    with pytest.raises(BudgetExceeded, match="request_limit"):
        await ledger.reserve("main", 1, MESSAGES, [])
    assert budget.steps_used == 1 and budget.total_cost_usd == 0
    with pytest.raises(BudgetExceeded, match="request_limit"):
        await BudgetLedger(configured(max_requests=1), BudgetState()).reserve("explorer", 1, MESSAGES, [])


async def test_partial_and_combined_authorization_cannot_overwrite_another_node(archived):
    cfg = configured()
    initial = BudgetLedger(cfg, BudgetState())
    a, b = await asyncio.gather(*(initial.reserve(node, 1, MESSAGES, []) for node in ("a", "b")))
    await asyncio.gather(initial.mark_sent(a.request_id), initial.mark_sent(b.request_id))
    snapshot = initial.snapshot()
    one = BudgetLedger(cfg, BudgetState(), snapshot=snapshot, retry_request=a.request_id)
    assert one.authorized_nodes == {a.request_id: ("a", 1)}
    with pytest.raises(RequestUncertain):
        await one.reserve("b", 1, MESSAGES, [])
    reserved = await one.reserve("a", 1, MESSAGES, [])
    assert reserved.retry_of == a.request_id and reserved.attempt == 2
    # 授权后尚未出站便中断。权限不持久化，明确批准才可再次预留。
    interrupted = BudgetLedger(cfg, BudgetState(), snapshot=one.snapshot())
    with pytest.raises(RequestUncertain):
        await interrupted.reserve("a", 1, MESSAGES, [])
    one = BudgetLedger(cfg, BudgetState(), snapshot=interrupted.snapshot(), retry_request=a.request_id)
    retry = await one.reserve("a", 1, MESSAGES, [])
    assert retry.attempt == 3 and retry.retry_of == a.request_id
    await one.mark_sent(retry.request_id)
    assert await one.settle(retry.request_id, archived[0])
    assert one.unresolved_nodes == {b.request_id: ("b", 1)}
    current = one.snapshot()
    assert not await one.settle(a.request_id, archived[1])
    assert one.snapshot() == current and one.budget.total_tokens == archived[0].usage.total_tokens
    second = BudgetLedger(cfg, BudgetState(), snapshot=current, retry_request=b.request_id)
    retry = await second.reserve("b", 1, MESSAGES, [])
    await second.mark_sent(retry.request_id)
    await second.settle(retry.request_id, archived[1])
    assert not second.unresolved and second.budget.unknown_requests == 2
    assert second.budget.physical_requests == 4 and second.budget.steps_used == 2
    assert second.budget.reserved_cost_usd == round(a.reserve_usd + b.reserve_usd, 8)
    both = BudgetLedger(cfg, BudgetState(), snapshot=snapshot, retry_request=[a.request_id, b.request_id])
    assert both.authorized_nodes == {a.request_id: ("a", 1), b.request_id: ("b", 1)}
    ra, rb = await asyncio.gather(*(both.reserve(node, 1, MESSAGES, []) for node in ("a", "b")))
    assert (ra.retry_of, rb.retry_of) == (a.request_id, b.request_id)


async def test_missing_and_explicit_zero_prices_and_tool_input_guard(archived):
    config = validated_config(AgentConfig(provider=LLMProvider.QWEN))
    assert config.pricing_mode == "unknown"
    with pytest.raises(BudgetExceeded, match="unknown_price"):
        await BudgetLedger(config, BudgetState()).reserve("explorer", 1, MESSAGES, [])
    profiles = dict(config.profiles)
    profiles[config.provider] = config.active_profile.model_copy(update={
        "input_price_per_1m_usd": 0.0, "output_price_per_1m_usd": 0.0,
    })
    free = validated_config(config, {"profiles": profiles})
    assert free.pricing_mode == "local_zero" and free.pricing_digest != config.pricing_digest
    assert (await BudgetLedger(free, BudgetState()).reserve("explorer", 1, MESSAGES, [])).reserve_usd == 0
    missing = read_usage(free, None, free.model)
    zero = read_usage(free, archived[0].usage, free.model)
    assert not missing.reported and zero.reported and zero.cost_usd == 0 and zero.total_tokens > 0
    assert missing.model_dump()["reported"] is False
    remote = AgentConfig()
    profiles = dict(remote.profiles)
    profiles[remote.provider] = remote.active_profile.model_copy(update={"base_url": free.base_url})
    custom = validated_config(remote, {"profiles": profiles})
    assert remote.input_bound and custom.input_bound is None
    with pytest.raises(BudgetExceeded, match="unknown_input_bound"):
        await BudgetLedger(custom, BudgetState()).reserve("explorer", 1, MESSAGES, [])
    with SandboxWorkspace(TASK) as box:
        tools = create_builtin_registry(box).to_openai_tools()
    cfg = configured(input_token_upper_bound=len(PROMPT.encode()) + 1024)
    await BudgetLedger(cfg, BudgetState()).reserve("explorer", 1, MESSAGES, [])
    with pytest.raises(BudgetExceeded, match="input_too_large"):
        await BudgetLedger(cfg, BudgetState()).reserve("explorer", 1, MESSAGES, tools)


async def test_pool_limits_shared_across_roots_and_releases_after_cancellation():
    pool = ModelRequestPool()
    ledgers = [BudgetLedger(configured(), BudgetState(), pool=pool) for _ in range(3)]
    full, wait = asyncio.Event(), asyncio.Event()

    async def acquire(ledger):
        async with ledger.slot():
            if pool.active == pool.limit:
                full.set()
            with request_output_limit(ledger.config.assistant_max_output_tokens):
                assert completion_options(ledger.config, 2048)["max_tokens"] == 1024
                await wait.wait()

    active = [asyncio.create_task(acquire(ledger)) for ledger in ledgers for _ in range(3)]
    try:
        await asyncio.wait_for(full.wait(), timeout=5)
        assert pool.active == pool.peak == 4 and max(x.local.peak for x in ledgers) == 2
        assert completion_options(configured(), 2048)["max_tokens"] == 2048
    finally:
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
    assert not pool.active and all(not ledger.local.active for ledger in ledgers)
    assert all(task.cancelled() for task in active)


async def test_real_checkpoint_write_failure_stops_dispatch(tmp_path):
    # 真实文件不能作为其子目录使用。账本写入失败必须停止后续派发。
    path = tmp_path / "checkpoint"
    path.touch()

    def persist(node, step, phase, response):
        (path / phase).write_text(json.dumps(ledger.snapshot()), encoding="utf8")

    ledger = BudgetLedger(configured(), BudgetState(), persist=persist)
    with pytest.raises(LedgerPersistenceError) as error:
        await ledger.reserve("main", 1, MESSAGES, [])
    assert isinstance(error.value.__cause__, OSError) and ledger.budget.physical_requests == 0
    with pytest.raises(LedgerPersistenceError):
        await ledger.reserve("main", 2, MESSAGES, [])


async def test_v1_unknown_request_count_and_historical_usage_are_not_invented(archived):
    cfg = configured()
    budget = BudgetState()
    budget.record_usage(archived[0].usage)
    ledger = BudgetLedger(cfg, budget, legacy=True)
    assert budget.total_tokens == archived[0].usage.total_tokens
    assert budget.physical_requests == 0 and not budget.physical_requests_complete
    assert budget.delta_tokens == budget.delta_cost_usd == 0
    req = await ledger.reserve("main", 2, MESSAGES, [])
    await ledger.mark_sent(req.request_id)
    await ledger.settle(req.request_id, archived[1])
    assert budget.total_tokens == sum(row.usage.total_tokens for row in archived[:2])
    assert budget.physical_requests == 1 and budget.delta_tokens == archived[1].usage.total_tokens
    assert not budget.physical_requests_complete

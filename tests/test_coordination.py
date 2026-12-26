"""真实账本竞争、只读分支取消、授权边界和独立复核恢复，不发起模型请求。"""
from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

from agent_harness.config import AgentConfig
from agent_harness.context.manager import with_advice
from agent_harness.loop.checkpoint import Checkpoint, checkpoint_lock, load_snapshot
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.engine import AgentLoop, initial_context, reminder_remaining, separate_legacy_advice
from agent_harness.loop.errors import RetryPolicy
from agent_harness.loop.evidence import EvidenceBook
from agent_harness.loop.explorer import exploration_tools
from agent_harness.loop.llm import OpenAICompatibleLLMClient
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.budget import BudgetExceeded, BudgetLedger, ModelRequestPool
from agent_harness.runtime.coordination import BRANCHES, Coordinator, run_siblings
from agent_harness.sandbox.candidate import CandidateDrift, freeze_candidate
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.trace import JsonlTraceWriter
from tests.test_candidate import SOURCE, TASK, fix_quota
from tests.test_checkpoint_v2 import cursor_at_start


def configured(tmp_path, **updates):
    fields = dict(max_steps=10, max_requests=10, max_output_tokens=512,
                  trace_dir=tmp_path / "traces", enable_plan_tool=False, enable_memory=False,
                  input_token_upper_bound=32_768, explore_team=True)
    return AgentConfig(**{**fields, **updates})


def run_spec(cfg, **options):
    return RunSpec.create(source="cli", config=cfg, repo=TASK.repo_path, task=TASK.prompt,
                          run_id=uuid4().hex, auto_approve_pytest=True, **options)


async def test_missing_key_after_admission_releases_unsent_reservation(tmp_path):
    cfg = configured(tmp_path)
    assert not cfg.has_api_key
    ledger = BudgetLedger(cfg, BudgetState())
    async with OpenAICompatibleLLMClient(cfg) as client, open_run(run_spec(cfg)) as session:
        assert client._sdk is None
        messages, tools, *_ = await initial_context(cfg, TASK.prompt, session.registry, None)
        with pytest.raises(ValueError, match="API Key"):
            await ledger.call(client, messages, tools, node="main", step=1)
        assert client._sdk is None
        assert not ledger.unresolved and not ledger.local.active
        assert ledger.budget.physical_requests == ledger.budget.reserved_cost_usd == 0
        entry, = ledger.snapshot()["records"]
        assert entry["phase"] == "released" and entry["reason"] == "before_send"
    await client.aclose()
    assert client._sdk is None
    with pytest.raises(RuntimeError, match="已关闭"):
        client.prepare_request()


@pytest.mark.parametrize("resource", ["step_limit", "request_limit", "main_reserve"])
async def test_last_assistant_allowance_is_reserved_once(tmp_path, resource):
    base = configured(tmp_path)
    amount = base.estimate_cost_usd(base.input_bound, base.max_output_tokens)
    limits = {
        "step_limit": {"max_steps": 7},
        "request_limit": {"max_requests": 7},
        "main_reserve": {"max_cost_usd": round(2.3 * amount, 8), "main_cost_reserve_usd": amount},
    }
    cfg = configured(tmp_path, **limits[resource])
    ledger = BudgetLedger(cfg, BudgetState())
    with pytest.raises(BudgetExceeded, match=resource):
        ledger.assistant_admission("explore_a")
    barrier = asyncio.Barrier(2)
    accepted, denied = [], []
    async with open_run(run_spec(cfg)) as session:
        async def compete(node):
            tools = exploration_tools(session.registry).to_openai_tools()
            await barrier.wait()
            try:
                entry = await ledger.reserve(node, 1, [{"role": "user", "content": TASK.prompt}], tools)
            except BudgetExceeded as exc:
                denied.append(exc.reason)
            else:
                accepted.append(entry)

        await run_siblings(session.spec.run_id, list(BRANCHES), compete)
    assert len(accepted) == 1 and denied == [resource]
    assert ledger.budget.steps_used == 1 and ledger.budget.reserved_cost_usd == amount
    await ledger.abandon(accepted[0].request_id)
    assert ledger.budget.physical_requests == ledger.budget.reserved_cost_usd == 0


async def test_four_investigation_steps_and_one_review_respect_main_capacity(tmp_path):
    cfg = configured(tmp_path, review_diff=True, progress_reminder=True)
    ledger = BudgetLedger(cfg, BudgetState())
    async with open_run(run_spec(cfg)) as session:
        readonly = exploration_tools(session.registry)
        tools = readonly.to_openai_tools()
        assert not {"edit_file", "create_file", "run_pytest", "run_command", "update_plan"}.intersection(
            tool.name for tool in readonly.list_specs()
        )
        messages, main_tools, *_ = await initial_context(cfg, TASK.prompt, session.registry, None)
        ledger.team_admission()
        for node in BRANCHES:
            for step in (1, 2):
                entry = await ledger.reserve(node, step, messages, tools if step == 1 else [])
                await ledger.abandon(entry.request_id)
            with pytest.raises(BudgetExceeded, match="node_step_limit"):
                await ledger.reserve(node, 3, messages, [])
        assert ledger.budget.steps_used == 4

        def remaining(*, sent=False, edited=False, can_edit=True):
            return reminder_remaining(cfg, ledger.budget.steps_used, sent=sent, edited=edited, can_edit=can_edit)

        assert remaining() is None
        for step in (5, 6, 7):
            entry = await ledger.reserve("main", step, messages, main_tools)
            await ledger.abandon(entry.request_id)
            assert remaining() == cfg.max_steps - step
            assert remaining(edited=True) is remaining(sent=True) is remaining(can_edit=False) is None
        ledger.assistant_admission("review")
        entry = await ledger.reserve("review", 1, messages, [])
        await ledger.abandon(entry.request_id)
        with pytest.raises(BudgetExceeded, match="node_step_limit"):
            await ledger.reserve("review", 2, messages, [])
        with pytest.raises(BudgetExceeded, match="step_limit"):
            ledger.assistant_admission("review")
        for step in (9, 10):
            entry = await ledger.reserve("main", step, messages, main_tools)
            await ledger.abandon(entry.request_id)
        with pytest.raises(BudgetExceeded, match="step_limit"):
            await ledger.reserve("main", 11, messages, main_tools)
    assert ledger.budget.steps_used == 10 and ledger.budget.physical_requests == 0
    assert ledger.node_usage("main")["steps"] == 5


async def test_single_advice_is_a_versioned_view_and_preserves_legacy_input(tmp_path):
    cfg = configured(tmp_path, explore_team=False, explore_evidence=True)
    async with open_run(run_spec(cfg)) as session:
        messages, tools, *_ = await initial_context(cfg, TASK.prompt, session.registry, None)
        original = messages[1]["content"]
        call = ToolCall(id=uuid4().hex, name="read_file", arguments_raw=json.dumps({"path": SOURCE}))
        result = await session.registry.execute(call, permission_policy=session.policy)
        assert result.ok
        book = EvidenceBook(session.sandbox)
        ids = book.observe(call, result.content)
        assert ids
        summary, info = book.handoff(result.content)
        refs = [book.items[key].reference(key) for key in info["cited"]]
        assert refs and refs[0]["call_id"] == call.id
        ledger = BudgetLedger(cfg, BudgetState())
        ledger.exploration = {"advice": dict(node="explorer", revision=0, summary=summary,
                                              evidence=refs, verified=True)}
        ledger.finish_exploration()
        reloaded = BudgetLedger(cfg, BudgetState(), snapshot=ledger.snapshot())

        def view(advice, revision=0):
            return with_advice(messages, revision=revision, workspace=session.sandbox, exploration=advice)

        assert summary in view(reloaded.explorer_advice)[1]["content"]
        assert view(reloaded.explorer_advice, 1) is messages
        assert messages[1]["content"] == original
        stored = view(dict(reloaded.explorer_advice, verified=False, evidence=[]))
        assert separate_legacy_advice(stored.copy(), stored[1]["content"], verified=False) is None
        for verified in (True, False):
            history = stored.copy()
            advice = separate_legacy_advice(history, original, verified=verified)
            assert history == messages and summary in stored[1]["content"]
            assert (view(advice) is messages) == verified
            assert view(advice, 1) is messages
        # 在真实的预留和本地凭据校验之间检查落盘输入，无需出站。
        path = tmp_path / "single.json"
        events = []
        async with OpenAICompatibleLLMClient(cfg) as client:
            loop = AgentLoop(config=cfg, llm=client, registry=session.registry, permission_policy=session.policy,
                             checkpoint=Checkpoint(path, session.sandbox, resume=True), on_event=events.append)
            first = Checkpoint(path, session.sandbox, resume=False)
            with first.lock:
                first.start(TASK.prompt, cfg, tools, messages, None, policy=loop.checkpoint_policy())
                first.save(TASK.prompt, session.spec.run_id, ledger.budget, cursor_at_start(messages),
                           None, ledger=ledger.snapshot())
            await loop.run(TASK.prompt)
        saved = load_snapshot(path)
        assert saved.budget.physical_requests == 0 and saved.cursor.messages == messages
        assert saved.main_messages == view(reloaded.explorer_advice)
        event, = [e for e in events if e.event_type == "llm_request"]
        assert event.payload["context_chars"] == sum(len(m["content"]) for m in saved.main_messages)
        assert not any(e.event_type == "explorer_started" for e in events)
        await fix_quota(session)
        assert view(reloaded.explorer_advice) is messages


async def cancel_when_waiting(session, *, slots):
    running = asyncio.create_task(session.run())
    try:
        async with asyncio.timeout(15):
            while not running.done():
                if session.loop and session.loop._coordinator:
                    ledger = session.loop._coordinator.ledger
                    if ledger.local.active == slots:
                        break
                await asyncio.sleep(0.01)
            else:
                await running
                pytest.fail("没有等待真实模型槽")
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    assert running.cancelled() and not ledger.local.active
    assert ledger.budget.physical_requests == 0


async def test_waiting_team_cancel_resume_and_permission_fingerprint(tmp_path):
    cfg = configured(tmp_path)
    path = tmp_path / "checkpoint.json"
    pool = ModelRequestPool(1)
    previous = None
    async with pool.slot():
        for resume in (False, True):
            spec = run_spec(cfg, checkpoint_path=path, resume=resume)
            events = []
            async with open_run(spec, request_pool=pool, on_event=events.append) as session:
                await cancel_when_waiting(session, slots=2)
                assert not any(task.get_name().startswith(spec.run_id) for task in asyncio.all_tasks())
                assert session.sandbox.changes == {}
            with checkpoint_lock(path):
                snapshot = load_snapshot(path)
                assert not snapshot.ledger["records"]
                branches = snapshot.ledger["coordination"]["branches"]
                inputs = {n: branches[n]["progress"]["inputs"] for n in BRANCHES}
                assert inputs["explore_a"] != inputs["explore_b"]
                if previous:
                    assert previous == inputs
                previous = inputs
            assert events[-1].event_type == "run_cancelled"
            assert {e.payload["node"] for e in events if e.event_type == "node_started"} == set(BRANCHES)
        for changed in ({"explore_team": False}, {"review_diff": True}):
            spec = run_spec(configured(tmp_path, **changed), checkpoint_path=path, resume=True)
            async with open_run(spec, request_pool=pool) as session:
                with pytest.raises(ValueError, match="拒绝混用"):
                    await asyncio.wait_for(session.run(), timeout=10)
    assert pool.active == 0


@pytest.mark.parametrize("settings, reason", [
    ({"max_steps": 9}, "step_limit"),
    ({"max_requests": 9}, "request_limit"),
    ({"provider": "qwen"}, "unknown_price"),
    ({"provider": "siliconflow", "input_token_upper_bound": None}, "unknown_input_bound"),
])
async def test_ineligible_team_skips_both_and_reaches_main(tmp_path, settings, reason):
    cfg = configured(tmp_path, **settings)
    pool = ModelRequestPool(1)
    events = []
    async with pool.slot(), open_run(run_spec(cfg), request_pool=pool, on_event=events.append) as session:
        await cancel_when_waiting(session, slots=1)
    assert [e.payload["node"] for e in events if e.event_type == "node_started"] == ["main"]
    assert [e.payload["reason"] for e in events if e.event_type == "team_joined"] == [reason]
    assert not any(e.event_type == "request_sent" for e in events)


async def test_review_restarts_from_verified_inputs_without_rerunning_pytest(tmp_path):
    path = tmp_path / "review.json"
    cfg = configured(tmp_path, explore_team=False, review_diff=True)
    pool = ModelRequestPool(1)
    expected = None
    async with pool.slot(), OpenAICompatibleLLMClient(cfg) as client:
        for resume in (False, True):
            spec = run_spec(cfg)
            async with open_run(spec) as session:
                trace = JsonlTraceWriter(cfg.trace_dir, spec.run_id)
                controller = CompletionController(cfg, TASK.prompt, session.sandbox,
                                                  session.verifier, session.policy, trace)
                cp = Checkpoint(path, session.sandbox, resume=resume)
                messages, tools, *_ = await initial_context(cfg, TASK.prompt, session.registry, None)
                with cp.lock:
                    old = cp.start(TASK.prompt, cfg, tools, messages, None)
                    cursor = old.cursor if old else cursor_at_start(messages)
                    if old:
                        controller.state = cursor.closeout
                        controller.confirmed_public = cursor.confirmed_public
                    budget = old.budget if old else BudgetState()
                    ledger = BudgetLedger(cfg, budget, pool=pool, snapshot=old.ledger if old else None)

                    def save(purpose=None):
                        cursor.closeout = controller.state
                        cursor.confirmed_public = controller.confirmed_public
                        cp.save(TASK.prompt, spec.run_id, budget, cursor, None, ledger=ledger.snapshot(),
                                in_flight=f"verification:{purpose}" if purpose else None)

                    controller.before_action, controller.after_action = save, save
                    coordinator = Coordinator(task=TASK.prompt, registry=session.registry, ledger=ledger,
                                              llm=client, retry=RetryPolicy(), trace=trace, save=save)
                    if not old:
                        for name, args in (
                            ("edit_file", dict(path=SOURCE, old_text="len(bucket) > self.max_requests",
                                               new_text="len(bucket) >= self.max_requests")),
                            ("edit_file", dict(path=SOURCE, old_text="bucket[0]) > self.window_seconds",
                                               new_text="bucket[0]) >= self.window_seconds")),
                            ("run_pytest", dict(target="tests/test_limiter.py")),
                        ):
                            call = ToolCall(id=uuid4().hex, name=name, arguments_raw=json.dumps(args))
                            result = await session.registry.execute(call, permission_policy=session.policy)
                            assert result.ok, result.content
                            controller.observe(1, call, result)
                        assert not cfg.closeout.enabled and coordinator.queue_review(1)
                    worker = asyncio.create_task(coordinator.review(controller))
                    try:
                        async with asyncio.timeout(40):
                            while not ledger.local.active and not worker.done():
                                await asyncio.sleep(0.02)
                            if worker.done():
                                await worker
                                pytest.fail("应已完成独立验收且正在等待模型名额")
                    finally:
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)
                    assert not ledger.local.active and budget.physical_requests == 0
                    saved = load_snapshot(path)
                    assert saved.cursor.closeout.public_runs == 1
                    assert saved.cursor.confirmed_public["review"].passed
                    progress = saved.ledger["coordination"]["review_progress"]
                    assert progress["candidate_digest"] == freeze_candidate(session.sandbox).digest
                    if expected:
                        assert progress == expected and saved.sequence == old.sequence
                    expected = progress
                    if old:
                        session.sandbox.resolve_path(SOURCE).write_bytes((TASK.repo_path / SOURCE).read_bytes())
                        with pytest.raises(CandidateDrift):
                            await coordinator.review(controller)

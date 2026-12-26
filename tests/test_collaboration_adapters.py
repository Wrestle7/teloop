"""在真实题目、只读工具、SQLite 和已公开用量上核对协作入口。这里不发送模型请求。"""
from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from agent_harness.cli import _collaboration_options, build_cli_spec, build_parser, main
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import build_trial_spec, load_benchmark_tasks
from agent_harness.loop.evidence import Brief, EvidenceBook, Finding
from agent_harness.loop.llm import LLMResponse, OpenAICompatibleLLMClient
from agent_harness.runtime import open_run, validated_config
from agent_harness.runtime.budget import BudgetLedger, ModelRequestPool
from agent_harness.runtime.spec import COLLABORATION_FIELDS
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.server.managed_store import StoreError, VERSION, _SCHEMA
from agent_harness.server.projection import TraceProjector, _node_fields
from agent_harness.server.service import ManagedRunService
from agent_harness.server.storage import SQLiteRunStore, _SCHEMA_SQL
from agent_harness.server.v2 import Create, _collaboration
from agent_harness.trace import JsonlTraceWriter, read_trace
from scripts.paired_effects import _single_handoff, _sources
from scripts.study_report import request_metrics


ROOT = Path(__file__).resolve().parents[1]
TASK = next(t for t in load_benchmark_tasks(ROOT / "benchmarks") if t.task_id == "task_01_rate_limiter")
OWNER = "local"


def _service(folder: Path, config: AgentConfig, pool=None):
    return ManagedRunService(
        SQLiteRunStore(folder / "history.db"), root=folder / "managed",
        repos={TASK.task_id: TASK.repo_path}, base_config=config, request_pool=pool,
        llm_factory=OpenAICompatibleLLMClient,
    )


def _request(**flags):
    return Create(repo_alias=TASK.task_id, task=TASK.prompt, auto_approve_pytest=True,
                  **flags).model_dump(mode="json", exclude_none=True)


@pytest.mark.parametrize("explore", [None, "explore", "explore_evidence", "explore_team"])
@pytest.mark.parametrize("review", [False, True])
async def test_t12_same_effective_options_and_legacy_binding(tmp_path, explore, review):
    base = AgentConfig(enable_memory=False)
    service = _service(tmp_path, base)
    flags = {explore: True} if explore else {}
    if review:
        flags["review_diff"] = True
    switches = ["--" + flag.replace("_", "-") for flag in flags]
    parser = build_parser()
    cli, evaluation = [validated_config(base, _collaboration_options(parser.parse_args([cmd, *switches]), parser))
                       for cmd in ("run", "eval")]
    cli_spec = build_cli_spec(cli, TASK.repo_path, TASK.prompt, auto_approve_pytest=True)
    trial = build_trial_spec(config=evaluation, task=TASK, run_id=uuid4().hex)
    managed, digest = await service._spec(_request(**flags), "run", "run", resume=False)
    old, before = await service._spec(_request(), "old", "old", resume=False)
    assert (before != digest) == (old.binding_digest != managed.binding_digest) == bool(flags)
    expected = {**flags, **({"explore": True} if explore == "explore_evidence" else {})}
    for spec in (cli_spec, trial, managed):
        assert not spec.config.closeout.enabled
        assert {k: True for k in COLLABORATION_FIELDS if getattr(spec.config, k)} == expected
        if not review and explore != "explore_team":
            assert not {"explore_team", "review_diff"}.intersection(spec.public_config())
    assert "review" not in _request(**flags)["pytest_scopes"]


@pytest.mark.parametrize("single", ["explore", "explore_evidence"])
async def test_incompatible_exploration_rejected_before_dispatch(tmp_path, single):
    flags = {single: True, "explore_team": True}
    for command in (["run", "--repo", str(TASK.repo_path)], ["eval"]):
        with pytest.raises(SystemExit) as err:
            main([*command, "--explore-team", "--" + single.replace("_", "-")])
        assert err.value.code == 2
    with pytest.raises(ValueError):
        validated_config(AgentConfig().model_copy(update=flags))
    service = _service(tmp_path, AgentConfig())
    with pytest.raises(StoreError) as error:
        await service._spec(_request(**flags), "run", "run", resume=False)
    assert error.value.status_code == 422
    assert not service.root.exists()


async def test_migrate_v2_once_and_preserve_accepted_attempt(tmp_path):
    service = _service(tmp_path, AgentConfig())
    store, uid = service.store, uuid4().hex
    with closing(sqlite3.connect(store.db_path)) as db:
        db.executescript(_SCHEMA_SQL + _SCHEMA)
        db.execute("PRAGMA user_version=2")
    request = _request()
    fingerprint = manifest_digest({"action": "create", "request": request})
    _, digest = await service._spec(request, uid, uid, resume=False)
    row, _ = await store.create_attempt(OWNER, uid, key=uuid4().hex, fingerprint=fingerprint,
                                        request=request, config_digest=digest, max_active=1)
    await asyncio.gather(store.init(), store.init(), store.init())
    backup, = tmp_path.glob("*.bak")
    for path, version in ((backup, 2), (store.db_path, VERSION)):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA user_version").fetchone()[0] == version
            assert db.execute("SELECT run_id,config_digest FROM run_control").fetchone() == (uid, row["config_digest"])
            assert ("detail_json" in {r[1] for r in db.execute("PRAGMA table_info(run_nodes)")}) == (version >= 3)
    assert (await store.detail(OWNER, uid))["status"] == row["status"]


async def test_preflight_and_durable_skips_while_real_model_slot_is_held(tmp_path):
    cfg = AgentConfig(enable_memory=False, max_steps=9, input_token_upper_bound=32768)
    capabilities = _collaboration(cfg, configured=True, sandbox_ready=True)
    assert capabilities["explore_team"]["reason"] == "step_limit"
    assert capabilities["review_diff"]["available"] and not cfg.closeout.enabled
    pool = ModelRequestPool(1)
    service = _service(tmp_path, cfg, pool)
    await service.store.init()
    await service.start()
    async with pool.slot():
        try:
            key = uuid4().hex
            request = _request(explore_team=True, review_diff=True)
            row = await service.create(OWNER, request, key=key)
            uid = row["run_id"]
            replay = await service.create(OWNER, {**request, "explore": False}, key=key)
            assert replay["replayed"] and replay["run_id"] == uid
            async with asyncio.timeout(15):
                while True:
                    detail = await service.store.detail(OWNER, uid)
                    nodes = {n["node_id"]: n for n in detail["nodes"]}
                    if nodes.get("main", {}).get("depends_on") == ["join"]:
                        break
                    assert detail["status"] == "running"
                    await asyncio.sleep(.02)
            assert nodes["join"]["depends_on"] == ["explore_a", "explore_b"]
            for node in ("explore_a", "explore_b", "join"):
                assert nodes[node]["status"] == "skipped" and nodes[node]["reason"] == "step_limit"
            assert detail["effective"]["review_diff"] and detail["effective"]["pytest_scopes"] == ["self_test"]
            await service.cancel(OWNER, uid)
        finally:
            await service.shutdown()
    result = await service.store.detail(OWNER, uid)
    assert not result["usage"] and result["status"] == "cancelled"
    await service.store.trim_events(OWNER, uid, through=result["last_seq"])
    assert (await service.store.detail(OWNER, uid))["nodes"] == result["nodes"]


async def test_real_read_only_sources_with_same_id_and_no_content_in_projection(tmp_path):
    uid = uuid4().hex
    cfg = AgentConfig(enable_memory=False, explore_team=True, trace_dir=tmp_path)
    spec = build_trial_spec(config=cfg, task=TASK, run_id=uid)
    store = SQLiteRunStore(tmp_path / "history.db")
    await store.init()
    await store.create_attempt(OWNER, uid, key=uuid4().hex, fingerprint=spec.binding_digest, request=_request(),
                               config_digest=spec.binding_digest, max_active=1)
    async with open_run(spec) as session:
        for node, path in (("explore_a", "src/limiter.py"), ("explore_b", "tests/test_limiter.py")):
            book = EvidenceBook(session.sandbox, node=node, revision=0)
            trace = JsonlTraceWriter(tmp_path / "exploration", f"{uid}-{node}")
            call = ToolCall(id=uuid4().hex, name="read_file", arguments_raw=json.dumps({"path": path}))
            result = await session.registry.execute(call, permission_policy=session.policy, trace=trace, step=1)
            ref, = book.observe(call, result.content)
            assert result.ok and ref == "E1"
            item = book.items[ref].reference(ref)
            payload = {"node": node, "revision": book.revision, "evidence": [item]}
            trace.write_event(1, "evidence_observed", payload)
            absolute = {**item, "path": str(TASK.repo_path / path)}
            assert not _node_fields({**payload, "evidence": [absolute]})["evidence"]
    sources = _sources(tmp_path, [(uid, {}, [])])
    assert set(sources) == {("explore_a", "E1", 0), ("explore_b", "E1", 0)}
    await TraceProjector(store, uid, 1, tmp_path, batch_size=1).close()
    events = await store.events(OWNER, uid)
    visible = [e["payload"]["evidence"][0] for e in events if e["event_type"] == "evidence_observed"]
    assert {r["node"] for r in visible} == {"explore_a", "explore_b"}
    for ref in visible:
        data = (TASK.repo_path / ref["path"]).read_bytes()
        assert ref["file_digest"] == sha256(data).hexdigest()
        assert ref["id"] == "E1" and "call_id" not in ref
    assert all("content" not in e["payload"] and "arguments_raw" not in e["payload"] for e in events)


async def test_legacy_handoff_requires_actual_sources_across_generations(tmp_path):
    ids = [uuid4().hex, uuid4().hex]
    cfg = AgentConfig(enable_memory=False, explore=True, explore_evidence=True, trace_dir=tmp_path)
    spec = build_trial_spec(config=cfg, task=TASK, run_id=ids[0])
    paths = ["src/limiter.py", "tests/test_limiter.py"]
    async with open_run(spec) as session:
        book = EvidenceBook(session.sandbox)
        for uid, path in zip(ids, paths, strict=True):
            trace = JsonlTraceWriter(tmp_path / "exploration", uid + "-explorer")
            call = ToolCall(id=uuid4().hex, name="read_file", arguments_raw=json.dumps({"path": path}))
            result = await session.registry.execute(call, permission_policy=session.policy, trace=trace, step=1)
            ref, = book.observe(call, result.content)
            assert result.ok
            trace.write_event(1, "explorer_sources", {"call_id": call.id, "locations": {ref: book.items[ref].location}})
        # 直接用公开题面和第一处实际位置校验旧交接协议，不调用模型。
        brief = Brief(findings=[Finding(evidence="E1", reason=TASK.prompt)])
        summary, info = book.handoff(brief.model_dump_json())
    payload = {"child_run_id": trace.run_id, "summary_chars": len(summary), "evidence": info}
    verified = _single_handoff(tmp_path, ids, payload, [paths[0]])
    assert info["observed"] == 2 and verified["count"] == 1 and verified["reference_hit"]
    assert "file_digest" not in info["cited"]["E1"]
    with pytest.raises(ValueError, match="身份"):
        _single_handoff(tmp_path, ids[:1], payload, paths)
    with pytest.raises(ValueError, match="来源数"):
        _single_handoff(tmp_path, ids[1:], payload, paths)


async def test_request_deduplication_on_archived_usage_and_explicit_retry(tmp_path):
    data = json.loads((ROOT / "benchmarks_real/results/20261215-closeout/qwen.json").read_text(encoding="utf8"))
    responses = []
    for row in data["empty"][:2]:
        raw = json.dumps(row["response"], ensure_ascii=False, separators=(",", ":"))
        assert sha256(raw.encode()).hexdigest() == row["digest"]
        responses.append(LLMResponse.model_validate(row["response"]))
    cfg = AgentConfig(provider="siliconflow", input_token_upper_bound=32768, max_output_tokens=2048)
    first, second = (JsonlTraceWriter(tmp_path, uuid4().hex) for _ in range(2))
    messages = [{"role": "user", "content": TASK.prompt}]
    ledger = BudgetLedger(cfg, BudgetState(), trace=first)
    a = await ledger.reserve("explore_a", 1, messages, [])
    b = await ledger.reserve("explore_b", 1, messages, [])
    await ledger.mark_sent(a.request_id)
    await ledger.mark_sent(b.request_id)
    await ledger.settle(a.request_id, responses[0])
    await ledger.abandon(b.request_id)
    resumed = BudgetLedger(cfg, ledger.budget.model_copy(), trace=second,
                           snapshot=ledger.snapshot(), retry_request=b.request_id)
    retry = await resumed.reserve("explore_b", 1, messages, [])
    await resumed.mark_sent(retry.request_id)
    await resumed.settle(retry.request_id, responses[1])
    events = read_trace(first.path) + read_trace(second.path)
    report = request_metrics(events + events, resumed.budget.model_dump(), ledger=resumed.snapshot())
    assert report["steps"] == 2 and report["physical_requests"] == 3 and report["retries"] == 1
    assert report["unknown_requests"] == 1 and report["reserved_cost_usd"] == b.reserve_usd
    assert report["total_tokens"] == sum(response.usage.total_tokens for response in responses)
    assert report["total_tokens"] < ledger.budget.total_tokens + resumed.budget.total_tokens
    with pytest.raises(ValueError, match="遗漏"):
        request_metrics(events, ledger=ledger.snapshot())

    store = SQLiteRunStore(tmp_path / "history.db")
    await store.init()
    request = _request(explore_team=True)
    await store.create_attempt(OWNER, first.run_id, key=uuid4().hex, fingerprint=manifest_digest(request),
                               request=request, config_digest=cfg.pricing_digest, max_active=1)
    await TraceProjector(store, first.run_id, 1, tmp_path).close()
    prior = await store.transition(first.run_id, 1, "interrupted")
    await store.resume_attempt(OWNER, first.run_id, second.run_id, state_version=prior["state_version"], max_active=1)
    await TraceProjector(store, second.run_id, 2, tmp_path).close()
    before = (await store.detail(OWNER, first.run_id))["usage"]
    after = (await store.detail(OWNER, second.run_id))["usage"]
    assert len(before) == 2 and len(after) == 3 and after[:2] == before
    assert after[-1]["retry_of"] == b.request_id and after[-1]["attempt_no"] == 2
    assert sum(item["sent"] for item in after) == report["physical_requests"]

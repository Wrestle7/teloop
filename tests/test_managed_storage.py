"""用独立磁盘库、真实文件计量和已归档的响应检查托管投影与恢复。"""
from __future__ import annotations

import asyncio
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

import pytest

from agent_harness.closeout import CloseoutConfig, Requirement
from agent_harness.config import AgentConfig
from agent_harness.loop.checkpoint import Checkpoint, Cursor, load_snapshot
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.engine import initial_context
from agent_harness.loop.llm import LLMResponse
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.budget import BudgetLedger
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.server.managed_store import StoreError, VERSION
from agent_harness.server.projection import TraceProjector, safe_effective
from agent_harness.server.storage import RunRecord, SQLiteRunStore, _SCHEMA_SQL, utc_now_iso
from agent_harness.tools import create_builtin_registry
from agent_harness.trace import JsonlTraceWriter


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "benchmarks/task_01_rate_limiter"
SOURCE = REPO / "tests/test_limiter.py"
TASK = json.loads((REPO / "task.json").read_text(encoding="utf8"))["prompt"]
OWNER = "local"
CONFIG = AgentConfig(provider="siliconflow", input_token_upper_bound=32768, max_output_tokens=2048)


def _archived():
    archive = ROOT / "benchmarks_real/results/20261215-closeout/qwen.json"
    row = json.loads(archive.read_text(encoding="utf8"))["empty"][0]
    body = json.dumps(row["response"], ensure_ascii=False, separators=(",", ":"))
    assert sha256(body.encode()).hexdigest() == row["digest"]
    return LLMResponse.model_validate(row["response"])


async def _create(store, key):
    return await store.create_attempt(
        OWNER, uuid4().hex, key=key, fingerprint=sha256(TASK.encode()).hexdigest(),
        request={"task": TASK, "repo_alias": REPO.name}, config_digest=CONFIG.pricing_digest, max_active=2,
    )


def _measure(writer, step):
    data = SOURCE.read_bytes()
    writer.write_event(step, "benchmark_probe", {"file": str(SOURCE), "size": len(data),
                                                 "sha256": sha256(data).hexdigest()})


@pytest.fixture
async def running(tmp_path):
    store = SQLiteRunStore(tmp_path / "runs.db", legacy_owner=OWNER)
    await store.init()
    row, created = await _create(store, uuid4().hex)
    assert created
    return store, row["run_id"]


async def test_transactional_migration_backup_and_owned_legacy_history(tmp_path):
    path = tmp_path / "history.db"
    old = SQLiteRunStore(path, legacy_owner=OWNER)
    uid = uuid4().hex
    # 按原服务的真实表结构建库。使用当前导入的归档响应计量这条本地历史。
    response = _archived()
    with closing(sqlite3.connect(path)) as db:
        db.executescript(_SCHEMA_SQL)
        db.execute("CREATE VIEW run_events AS SELECT run_id FROM runs")
        db.commit()
    await old.create_run(RunRecord(run_id=uid, status="running", provider=CONFIG.provider.value,
                                   model=response.usage.served_model or CONFIG.model,
                                   repo_path=str(REPO), task=TASK, created_at=utc_now_iso()))
    await old.finish_run(uid, status="completed", total_tokens=response.usage.total_tokens,
                         cost_usd=response.usage.cost_usd, steps_used=1)
    before = await old.get_run(uid)
    with pytest.raises(sqlite3.OperationalError, match="run_events"):
        await old.init()
    assert await old.get_run(uid) == before
    backup, = tmp_path.glob("*.bak")
    assert await SQLiteRunStore(backup).get_run(uid) == before
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("runs",)]
        db.execute("DROP VIEW run_events")
    await asyncio.gather(*(old.init() for _ in range(4)))
    assert len(list(tmp_path.glob("*.bak"))) == 2
    assert await old.read(lambda db: db.execute("PRAGMA user_version").fetchone()[0]) == VERSION
    assert await old.read(lambda db: db.execute("PRAGMA journal_mode").fetchone()[0]) == "wal"
    detail = await old.detail(OWNER, uid)
    assert detail["root_run_id"] == uid and detail["source"] == "v1" and not detail["allowed_actions"]
    assert detail["budget"]["total_tokens"] == response.usage.total_tokens
    assert str(REPO) not in str(detail) and "task" not in detail
    assert not await old.list_managed("other")
    with pytest.raises(StoreError) as error:
        await old.detail("other", uid)
    assert error.value.status_code == 404
    row, _ = await _create(old, uuid4().hex)
    assert await old.get_run(row["run_id"]) is None and await old.list_runs() == [before]


async def test_multi_source_reconnect_partial_tail_and_expiry(running, tmp_path):
    store, uid = running
    writers = [JsonlTraceWriter(tmp_path, uid), JsonlTraceWriter(tmp_path / "exploration", uid + "-explorer")]
    first = (await store.events(OWNER, uid))[0]
    for step in range(530):
        _measure(writers[step % 2], step)
    source = JsonlTraceWriter(tmp_path / "staging", uid)
    _measure(source, 530)
    fragment = source.path.read_bytes()
    with writers[0].path.open("ab") as stream:
        stream.write(fragment[:len(fragment) // 2])
    readers = [TraceProjector(store, uid, 1, tmp_path) for _ in range(2)]
    await asyncio.gather(*(projector.flush() for projector in readers))
    assert (await store.detail(OWNER, uid))["last_seq"] == first["seq"] + 530
    await asyncio.gather(*(projector.close() for projector in readers))
    assert (await store.detail(OWNER, uid))["trace_incomplete"]
    with writers[0].path.open("ab") as stream:
        stream.write(fragment[len(fragment) // 2:])
    await TraceProjector(store, uid, 1, tmp_path).close()
    assert not (await store.detail(OWNER, uid))["trace_incomplete"]
    events = [first]
    while page := await store.events(OWNER, uid, after=events[-1]["seq"]):
        events.extend(page)
    assert [item["seq"] for item in events] == list(range(1, 534))
    assert sum(item["event_type"] == "trace_incomplete" for item in events) == 1
    observed = [item for item in events if item["event_type"] == "benchmark_probe"]
    assert sorted(item["step"] for item in observed) == list(range(531))
    assert {item["source"] for item in observed} == {"main", "explorer"}
    assert all(item["payload"] == {} for item in observed)
    with pytest.raises(StoreError) as error:
        await store.events("other", uid)
    assert error.value.status_code == 404
    with pytest.raises(StoreError):
        await store.trim_events(OWNER, uid, through=first["seq"])
    await store.cancel(OWNER, uid)
    await store.transition(uid, 1, "cancelled")
    assert await store.trim_events(OWNER, uid, through=first["seq"]) == 1
    with pytest.raises(StoreError) as error:
        await store.events(OWNER, uid)
    assert error.value.status_code == 410
    assert (await store.events(OWNER, uid, after=first["seq"]))[0] == events[1]


async def test_offset_and_events_rollback_together(running, tmp_path):
    store, uid = running
    writer = JsonlTraceWriter(tmp_path, uid)
    for step in range(3):
        _measure(writer, step)
    projector = TraceProjector(store, uid, 1, tmp_path)
    # 真实的唯一约束冲突发生在第二行。第一行、序号和偏移都必须一起回退。
    await store.write(lambda db: db.execute("CREATE UNIQUE INDEX by_name ON run_events(run_id,event_type)"))
    with pytest.raises(sqlite3.IntegrityError):
        await projector.flush()
    assert not await store.read(lambda db: db.execute("SELECT 1 FROM projection_offsets").fetchall())
    assert (await store.get_attempt(OWNER, uid))["last_seq"] == len(await store.events(OWNER, uid)) == 1
    await store.write(lambda db: db.execute("DROP INDEX by_name"))
    await projector.close()
    assert [event["seq"] for event in await store.events(OWNER, uid)] == [1, 2, 3, 4]


async def test_idempotency_approval_cancel_and_generation_races(tmp_path):
    store = SQLiteRunStore(tmp_path / "race.db")
    await store.init()
    key = uuid4().hex
    requests = await asyncio.gather(*(_create(store, key) for _ in range(8)))
    assert sum(created for _, created in requests) == 1
    uid, = {row["run_id"] for row, _ in requests}
    with pytest.raises(StoreError) as error:
        await store.lookup(OWNER, key, sha256(SOURCE.read_bytes()).hexdigest())
    assert error.value.status_code == 409
    action = {"tool": "run_pytest", "purpose": "self_test", "arguments": {"target": "tests/test_limiter.py"}}
    action["digest"] = sha256(json.dumps(action).encode()).hexdigest()
    aid = uuid4().hex
    row = await store.create_approval(uid, 1, approval_id=aid, action=action, expires_at=time.time() + 60)
    version = row["state_version"]
    assert (await store.heartbeat(uid, 1))["state_version"] == version
    assert (await store.detail(OWNER, uid))["approval"]["action"] == action
    decision, cancel = await asyncio.gather(
        store.decide_approval(OWNER, uid, aid, generation=1, state_version=version, allow=True),
        store.cancel(OWNER, uid, state_version=version), return_exceptions=True,
    )
    assert sorted(409 if isinstance(r, StoreError) and r.status_code == 409 else 200 for r in (decision, cancel)) == [200, 409]
    if isinstance(cancel, StoreError):
        await store.cancel(OWNER, uid)
    with pytest.raises(StoreError):
        store.claim_action(uid, 1, approval_id=aid, digest=action["digest"])
    assert (await store.get_approval(OWNER, uid, aid))["status"] == "invalidated"
    await store.transition(uid, 1, "cancelled")
    parent, _ = await _create(store, uuid4().hex)
    pid = parent["run_id"]
    stopped = await store.transition(pid, 1, "interrupted")
    tries = await asyncio.gather(*(
        store.resume_attempt(OWNER, pid, uuid4().hex, state_version=stopped["state_version"], max_active=2)
        for _ in range(4)
    ), return_exceptions=True)
    assert sum(isinstance(r, StoreError) and r.status_code == 409 for r in tries) == 3
    current, = await store.active_attempts()
    assert current["parent_run_id"] == pid and current["generation"] == 2
    with pytest.raises(StoreError):
        await store.transition(pid, 1, "error")
    assert (await store.detail(OWNER, pid))["latest_run_id"] == current["run_id"]
    assert len(await store.list_managed(OWNER)) == 2


async def test_checkpoint_and_trace_charge_one_physical_request(running, tmp_path):
    store, uid = running
    writer = JsonlTraceWriter(tmp_path, uid)
    response = _archived()
    with SandboxWorkspace(REPO) as box:
        registry = create_builtin_registry(box)
        messages, tools, *_ = await initial_context(CONFIG, TASK, registry, None)
        checkpoint = Checkpoint(tmp_path / "checkpoint.json", box, resume=False)
        budget = BudgetState()
        cursor = Cursor(messages=messages, turns=[], reads=[], plan_only=0, ranges={}, redundant={},
                        rejections=0, failed_calls=set(), edited=False, failures=[])
        with checkpoint.lock:
            checkpoint.start(TASK, CONFIG, tools, messages, None)
            ledger = BudgetLedger(CONFIG, budget, trace=writer)
            req = await ledger.reserve("main", 1, messages, tools)
            await ledger.mark_sent(req.request_id)
            await ledger.settle(req.request_id, response)
            checkpoint.save(TASK, uid, budget, cursor, None, response, ledger=ledger.snapshot())
            saved = load_snapshot(checkpoint.path)
        # 先用检查点修复落后的索引，后到达的 Trace 不应再次记账。
        await store.sync_checkpoint(uid, 1, saved)
        await TraceProjector(store, uid, 1, tmp_path).close()
        await store.sync_checkpoint(uid, 1, saved)
    detail = await store.detail(OWNER, uid)
    entry, = detail["usage"]
    assert entry["request_id"] == req.request_id and entry["phase"] == "settled"
    assert detail["budget"]["total_tokens"] == entry["usage"]["total_tokens"] == response.usage.total_tokens
    assert entry["usage"]["served_model"] == response.usage.served_model
    assert detail["budget"]["physical_requests"] == 1
    assert not {"task", "owner_id", "request", "response", "trace_path"}.intersection(detail)


async def test_interruption_releases_unsent_and_preserves_sent_risk(running, tmp_path):
    store, uid = running
    budget = BudgetState()
    with SandboxWorkspace(REPO) as box:
        registry = create_builtin_registry(box)
        messages, tools, *_ = await initial_context(CONFIG, TASK, registry, None)
        checkpoint = Checkpoint(tmp_path / "checkpoint.json", box, resume=False)
        cursor = Cursor(messages=messages, turns=[], reads=[], plan_only=0, ranges={}, redundant={},
                        rejections=0, failed_calls=set(), edited=False, failures=[])
        with checkpoint.lock:
            checkpoint.start(TASK, CONFIG, tools, messages, None)
            ledger = BudgetLedger(CONFIG, budget)
            first = await ledger.reserve("main", 1, messages, tools)
            other = await ledger.reserve("explorer", 1, messages, tools)
            # 停在持久化发送意图与调用供应商之间，无网络请求或合成响应。
            await ledger.mark_sent(first.request_id)
            checkpoint.save(TASK, uid, budget, cursor, None, ledger=ledger.snapshot())
        saved = load_snapshot(checkpoint.path)
        await store.sync_checkpoint(uid, 1, saved)
        assert saved.budget.unknown_requests == 0
        assert saved.budget.reserved_cost_usd == round(first.reserve_usd + other.reserve_usd, 8)
        await store.transition(uid, 1, "interrupted", summary={"budget": saved.budget.model_dump(mode="json")})
        result = await store.detail(OWNER, uid)
        restored = BudgetLedger(CONFIG, saved.budget, snapshot=saved.ledger)
        assert result["budget"] == result["summary"]["budget"]
        assert result["budget"]["unknown_request_ids"] == list(restored.unresolved) == [first.request_id]
        assert result["budget"]["reserved_cost_usd"] == restored.budget.reserved_cost_usd == first.reserve_usd
        assert result["budget"]["physical_requests"] == result["budget"]["unknown_requests"] == 1
        assert [(item["phase"], item["sent"]) for item in result["usage"]] == [("unknown", True), ("released", False)]


async def test_approval_expires_before_dispatch_and_cancel_is_consumed(running):
    store, uid = running
    aid = uuid4().hex
    action = {"tool": "run_pytest", "purpose": "self_test", "arguments": {"target": "tests/test_limiter.py"}}
    action["digest"] = sha256(json.dumps(action).encode()).hexdigest()
    expiry = time.time() + 1.0
    row = await store.create_approval(uid, 1, approval_id=aid, action=action, expires_at=expiry)
    decided = await store.decide_approval(OWNER, uid, aid, generation=1,
                                          state_version=row["state_version"], allow=True)
    seq = decided["approval"]["seq"]
    with pytest.raises(StoreError):
        store.confirm_control(uid, 1, seq)
    with pytest.raises(StoreError):
        store.claim_action(uid, 1, approval_id=aid, digest=sha256(SOURCE.read_bytes()).hexdigest())
    await asyncio.sleep(max(0, expiry - time.time()) + 0.01)
    with pytest.raises(StoreError, match="到期"):
        store.claim_action(uid, 1, approval_id=aid, digest=action["digest"])
    record = await store.get_approval(OWNER, uid, aid)
    assert record["status"] == "expired" and record["decision"] == "approved"
    await store.cancel(OWNER, uid)
    await store.transition(uid, 1, "cancelled")
    commands = await store.read(lambda db: dict(db.execute("SELECT kind,status FROM run_commands")))
    assert commands == {"approved": "invalidated", "cancel": "consumed"}


async def test_frozen_limits_and_real_verification_by_revision(tmp_path):
    store = SQLiteRunStore(tmp_path / "evidence.db")
    await store.init()
    node = "tests/test_limiter.py::test_enforces_exact_max_requests"
    requirement = Requirement(id="limit", text=TASK[:200], tests=(node,), instances=(node,))
    cfg = AgentConfig(provider="siliconflow", max_steps=6, max_requests=8,
                      closeout=CloseoutConfig(coverage=True, requirements=(requirement,)))
    spec = RunSpec.create(source="managed", repo=REPO, run_id=uuid4().hex, config=cfg,
                          repo_label=REPO.name, task=TASK, auto_approve_pytest=True)
    effective = {**spec.public_config(), "max_requests": cfg.request_limit, "pytest_scopes": ["submission"]}
    await store.create_attempt(OWNER, spec.run_id, key=uuid4().hex, fingerprint=spec.binding_digest,
                               request={"task": TASK, "repo_alias": REPO.name, "_effective": effective},
                               config_digest=spec.binding_digest, max_active=1)
    trace = JsonlTraceWriter(tmp_path, spec.run_id)
    async with open_run(spec) as session:
        controller = CompletionController(cfg, TASK, session.sandbox, session.verifier, session.policy, trace)
        await controller.cover(0)
        before = controller.state.evidence["limit"]
        args = {"path": "src/limiter.py", "old_text": "> self.max_requests:", "new_text": ">= self.max_requests:"}
        edit = ToolCall(id=uuid4().hex, name="edit_file", arguments_raw=json.dumps(args))
        result = await session.registry.execute(edit, permission_policy=session.policy, trace=trace, step=1)
        assert result.ok
        controller.observe(1, edit, result)
        await controller.cover(2)
        after = controller.state.evidence["limit"]
        public = await controller.verify_public(2, "submission")
    await TraceProjector(store, spec.run_id, 1, tmp_path).close()
    detail = await store.detail(OWNER, spec.run_id)
    prior, current = detail["evidence"]
    assert prior["revision"] == 0 and current["revision"] == 1
    assert prior["requirements"]["limit"]["status"] == before.status == "failed"
    assert current["requirements"]["limit"]["status"] == after.status == "verified"
    assert prior["requirements"]["limit"]["candidate_digest"] != current["candidate_digest"]
    assert current["tests_digest"] == public.tests_digest
    assert current["environment_digest"] == public.environment_digest
    assert current["public_checks"]["submission"]["passed"] == public.passed
    assert current["requirements"]["limit"]["checks"][0]["observed_count"] == 1
    assert detail["effective"]["max_steps"] == 6 and detail["effective"]["max_requests"] == 8
    assert detail["effective"]["model"] == cfg.model and detail["effective"]["pytest_scopes"] == ["submission"]
    assert "task" not in detail and "trace_dir" not in detail["effective"]
    assert not any("content" in e["payload"] for e in await store.events(OWNER, spec.run_id))
    for denied in (str(REPO), str(SOURCE.relative_to(ROOT)), CONFIG.active_profile.base_url):
        assert safe_effective({"model": denied})["model"] is None

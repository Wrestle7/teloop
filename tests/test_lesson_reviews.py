"""以真实公开失败、SQLite 事务和占满的模型池验证经验治理，不发送模型请求。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent_harness.closeout import CloseoutConfig, Requirement
from agent_harness.config import AgentConfig
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.llm import OpenAICompatibleLLMClient
from agent_harness.memory.store import reviewed_lesson
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.budget import ModelRequestPool
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.schemas import ToolCall
from agent_harness.server.lessons import Proposal, Review, decide, managed_lessons, propose
from agent_harness.server.managed_store import StoreError
from agent_harness.server.projection import TraceProjector
from agent_harness.server.service import ManagedRunService
from agent_harness.server.storage import SQLiteRunStore
from agent_harness.server.v2 import Create
from agent_harness.trace import JsonlTraceWriter
from scripts.trace_review import published_lessons


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "benchmarks/task_01_rate_limiter"
RULES = ROOT / "benchmarks/task_06_invoice_ledger"
TASK = json.loads((REPO / "task.json").read_text(encoding="utf8"))["prompt"]
QUOTA = "test_enforces_exact_max_requests"
WINDOW = "test_exact_window_boundary_expires_old_event"
OWNER = "local"


def test_real_archive_hash_survives_but_raw_review_cannot_be_published():
    directory = ROOT / "benchmarks_real"
    records, _ = published_lessons(directory, set(), extended=True)
    reviews = json.loads((directory / "reviews/deepseek-060647.json").read_text(encoding="utf8"))
    item = records["tag-input-matrix"]
    review = reviews[item.source_run]
    assert reviewed_lesson(review, item.source_task, item.source_run).review_sha256 == item.review_sha256
    with pytest.raises(ValueError, match="来源"):
        reviewed_lesson(review, item.source_task, "")
    # 用归档中确有的非公开断言核验说明试投正文，原回放材料本身保持只读。
    with pytest.raises(ValueError, match="非公开"):
        reviewed_lesson(dict(review, lesson=dict(review["lesson"], lesson=review["evidence"])),
                        item.source_task, item.source_run)


def _service(path):
    return ManagedRunService(
        SQLiteRunStore(path / "history.db"), root=path / "managed",
        repos={"limiter": REPO, "invoice": RULES}, request_pool=ModelRequestPool(1),
        base_config=AgentConfig(input_token_upper_bound=32768), llm_factory=OpenAICompatibleLLMClient,
    )


async def _record(service, task, *, alias="limiter", owner=OWNER, test=None):
    options = None
    if test:
        name = f"tests/test_limiter.py::{test}"
        mapped = Requirement(id="quota" if test == QUOTA else "window", text=TASK, tests=(name,), instances=(name,))
        options = CloseoutConfig(coverage=True, requirements=(mapped,))
    request = Create(task=task, repo_alias=alias, auto_approve_pytest=True,
                     closeout=options).model_dump(mode="json", exclude_none=True)
    uid = uuid4().hex
    spec, digest = await service._spec(request, uid, uid, resume=False)
    request["_effective"] = dict(spec.public_config(), enable_lessons=True)
    row, created = await service.store.create_attempt(owner, uid, key=uuid4().hex, fingerprint=digest, request=request,
                                                      config_digest=digest, max_active=10)
    assert created
    return row, spec


async def _failure(service, test, *, repair=False):
    row, spec = await _record(service, TASK, test=test)
    uid = row["run_id"]
    trace = JsonlTraceWriter(spec.config.trace_dir, uid)
    async with open_run(spec, managed_lessons=await managed_lessons(service.store, row, spec)) as session:
        controller = CompletionController(spec.config, spec.task, session.sandbox, session.verifier, session.policy, trace)
        public = await controller.verify_public(1, "submission")
        assert public.exit_code == 1 and not public.passed
        await controller.cover(2)
        assert next(iter(controller.state.evidence.values())).status == "failed"
        if repair:
            for name in ("max_requests", "window_seconds"):
                arguments = dict(path="src/limiter.py", old_text=f"> self.{name}:", new_text=f">= self.{name}:")
                call = ToolCall(id=uuid4().hex, name="edit_file", arguments_raw=json.dumps(arguments))
                result = await session.registry.execute(call, permission_policy=session.policy, trace=trace)
                assert result.ok
                controller.observe(3, call, result)
            assert (await controller.verify_public(4, "submission")).passed
        digest = freeze_candidate(session.sandbox).digest
    await TraceProjector(service.store, uid, 1, spec.config.trace_dir).close()
    await service.store.transition(uid, 1, "finished", summary={"candidate_digest": digest})
    return uid


async def _approve(store, item):
    command = Review(action="approve", version=item["version"])
    return await store.write(lambda db: decide(db, OWNER, item["id"], command))


async def test_review_requires_real_public_failure_and_owner_scope(tmp_path):
    service = _service(tmp_path)
    store = service.store
    await store.init()
    uid = await _failure(service, QUOTA, repair=True)
    item = await store.write(lambda db: propose(db, OWNER, uid))
    assert item["status"] == "pending" and item["version"] == 1
    assert item == await store.write(lambda db: propose(db, OWNER, uid))
    assert QUOTA in item["topic"] and any("实际收集 1 项" in f for f in item["public_evidence"])
    assert any("更换候选" in f for f in item["public_evidence"])
    assert TASK not in str(item) and str(tmp_path) not in str(item)
    with pytest.raises(StoreError) as denied:
        await store.write(lambda db: propose(db, uuid4().hex, uid))
    assert denied.value.status_code == 404
    with pytest.raises(ValueError):
        Proposal.model_validate({"lesson": TASK})
    other = f"pytest {QUOTA}"
    first, spec = await _record(service, other)
    assert not await managed_lessons(store, first, spec)
    race = await asyncio.gather(*(_approve(store, item) for _ in range(4)), return_exceptions=True)
    active, = [r for r in race if isinstance(r, dict)]
    assert active["version"] == 2 and active["status"] == "active"
    assert sum(isinstance(r, StoreError) and r.status_code == 409 for r in race) == 3
    assert not await managed_lessons(store, first, spec)
    for task, repo, owner in ((other, "invoice", OWNER), (other, "limiter", uuid4().hex),
                              (" \n" + TASK.upper() + " ", "limiter", OWNER)):
        record, current = await _record(service, task, alias=repo, owner=owner)
        assert not await managed_lessons(store, record, current)
    target, spec = await _record(service, other)
    eval_spec = RunSpec.create(source="eval", repo=REPO, task=other, config=spec.config)
    for wrong in (eval_spec, current):
        with pytest.raises(StoreError) as mismatch:
            await managed_lessons(store, target, wrong)
        assert mismatch.value.status_code == 409
    lessons = await managed_lessons(store, target, spec)
    assert [item.id for item in lessons] == [active["id"]]
    async with open_run(spec, managed_lessons=lessons) as run:
        assert [c.lesson.id for c in run.memory_bundle.selected_lessons] == [active["id"]]
    await store.cancel(OWNER, first["run_id"])
    await store.transition(first["run_id"], 1, "cancelled")
    with pytest.raises(StoreError) as missing:
        await store.write(lambda db: propose(db, OWNER, first["run_id"]))
    assert missing.value.status_code == 422


async def test_frozen_ids_survive_new_approval_then_detect_disablement_on_resume(tmp_path):
    service = _service(tmp_path)
    store = service.store
    await store.init()
    first = await _failure(service, QUOTA)
    item = await _approve(store, await store.write(lambda db: propose(db, OWNER, first)))
    await service.start()
    async with service.request_pool.slot():
        async def stop_when_ready(uid):
            async with asyncio.timeout(30):
                while True:
                    snapshot = await store.detail(OWNER, uid)
                    # 续跑等候模型槽时没有新的业务进度，应复用上一代检查点。
                    events = {entry["event_type"] for entry in await store.events(OWNER, uid)}
                    started = "run_resumed" if snapshot["parent_run_id"] else "checkpoint_saved"
                    if started in events and "llm_request" in events and snapshot["memory"]:
                        break
                    assert snapshot["status"] == "running"
                    await asyncio.sleep(0.02)
            assert snapshot["memory"]["selected"] == [item["id"]]
            await service.shutdown()
            interrupted = await store.get_attempt(OWNER, uid)
            assert interrupted["status"] == "interrupted"
            assert not interrupted["budget"]["physical_requests"]
            return interrupted

        try:
            request = Create(task=f"pytest {QUOTA}", repo_alias="limiter").model_dump(mode="json", exclude_none=True)
            initial = await service.create(OWNER, request, key=uuid4().hex)
            parent = await stop_when_ready(initial["run_id"])
            added = await _failure(service, WINDOW)
            another = await _approve(store, await store.write(lambda db: propose(db, OWNER, added)))
            assert WINDOW in another["topic"] and first != added
            await service.start()
            child = await service.resume(OWNER, parent["run_id"], key=uuid4().hex, state_version=parent["state_version"])
            interrupted = await stop_when_ready(child["run_id"])
            disable = Review(action="disable", version=item["version"])
            retired = await store.write(lambda db: decide(db, OWNER, item["id"], disable))
            assert retired["status"] == "deprecated"
            await service.start()
            with pytest.raises(StoreError) as stale:
                await service.resume(OWNER, child["run_id"], key=uuid4().hex, state_version=interrupted["state_version"])
            assert stale.value.status_code == 409 and "经验" in str(stale.value)
            assert (await store.get_attempt(OWNER, child["run_id"]))["latest"]
        finally:
            await service.shutdown()


async def test_disable_lessons_preserves_real_project_rules(tmp_path):
    config = AgentConfig(trace_dir=tmp_path, enable_lessons=False)
    task = json.loads((RULES / "task.json").read_text(encoding="utf8"))["prompt"]
    spec = RunSpec.create(source="cli", repo=RULES, task=task, config=config)
    async with open_run(spec) as run:
        assert run.memory_bundle.project_rules.source_file == "AGENTS.md"
        assert run.memory_bundle.project_rules.content and not run.memory_bundle.selected_lessons
        assert run.memory_bundle.total_lessons_scanned == 0
    config = config.model_copy(update={"enable_memory": False})
    async with open_run(RunSpec.create(source="cli", repo=RULES, task=task, config=config)) as run:
        assert run.memory_bundle is None

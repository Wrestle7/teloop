"""真实 SQLite、文件锁、进程退出、验收授权与检查点之间的交界。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import multiprocessing
import os
from pathlib import Path
import shutil
import threading
from time import perf_counter
from uuid import uuid4

import pytest

from agent_harness.loop import OpenAICompatibleLLMClient
from agent_harness.loop.checkpoint import Checkpoint, load_snapshot
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.engine import initial_context
from agent_harness.loop.verifier import PytestCompletionVerifier
from agent_harness.runtime import RunOutcome
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.schemas import BudgetState, StopReason
from agent_harness.server.approvals import ManagedPermissionPolicy
from agent_harness.server.managed_store import StoreError
from agent_harness.server.scratch import AttemptScratch
from agent_harness.server.service import ManagedRunService
from agent_harness.server.storage import SQLiteRunStore
from agent_harness.tools import create_builtin_registry
from agent_harness.tools.permissions import PermissionLevel
from agent_harness.trace import JsonlTraceWriter
from tests.test_checkpoint_v2 import CFG, TASK, cursor_at_start


def service_at(directory: Path, observe=None, *, approval_timeout_sec=180) -> ManagedRunService:
    # 使用真实装配。进程退出点位于工作区复制后、模型客户端创建前。
    return ManagedRunService(
        SQLiteRunStore(directory / "service.db"), base_config=CFG, root=directory / "runs",
        repos={TASK.task_id: TASK.repo_path}, llm_factory=OpenAICompatibleLLMClient,
        on_sandbox_created=observe, approval_timeout_sec=approval_timeout_sec,
    )


async def accept(service: ManagedRunService, owner: str) -> dict:
    await service.store.init()
    request = {"repo_alias": TASK.task_id, "task": TASK.prompt}
    run = uuid4().hex
    fingerprint = manifest_digest({"action": "create", "request": request})
    _, digest = await service._spec(request, run, run, resume=False)
    row, created = await service.store.create_attempt(
        owner, run, key=uuid4().hex, fingerprint=fingerprint, request=request,
        config_digest=digest, max_active=4,
    )
    assert created
    return row


@asynccontextmanager
async def checkpoint_at(service, row, *, timeout=10):
    run = row["run_id"]

    def check_cancel():
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError

    with SandboxWorkspace(service.repos[TASK.task_id]) as box:
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, create_builtin_registry(box), None)
        cp = Checkpoint(service.checkpoint_path(run), box, resume=False)
        policy = ManagedPermissionPolicy(
            service.store, row, scopes=frozenset({"self_test"}), commands=False,
            timeout=timeout, write_guard=None, check_cancel=check_cancel,
        )
        policy.attach(cp)
        with cp.lock:
            cp.start(TASK.prompt, CFG, tools, messages, None)
            cursor = cursor_at_start(messages)
            control = CompletionController(CFG, TASK.prompt, box, PytestCompletionVerifier(box),
                                           policy, JsonlTraceWriter(service.trace_dir(run), run))
            cursor.closeout = control.state
            budget = BudgetState()

            def save(purpose=None, *, stop=None):
                cursor.confirmed_public = {} if stop else control.confirmed_public
                return cp.save(TASK.prompt, run, budget, cursor, None,
                               in_flight=f"verification:{purpose}" if purpose else None, stop=stop)

            save()
            control.before_action, control.after_action = save, save
            yield cp, control, save


async def await_approval(store, owner, run):
    async with asyncio.timeout(10):
        while True:
            detail = await store.detail(owner, run)
            if detail["approval"]:
                return detail["approval"]["approval_id"], detail["state_version"]
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("decision", ["approve", "deny", "expire"])
async def test_only_durable_results_consume_scoped_approval(tmp_path, decision):
    service = service_at(tmp_path)
    owner = uuid4().hex
    row = await accept(service, owner)
    store, run = service.store, row["run_id"]
    async with checkpoint_at(service, row, timeout=0.6 if decision == "expire" else 10) as (cp, control, _):
        async with asyncio.TaskGroup() as group:
            job = group.create_task(control.verify_public(1, "submission"))
            aid, version = await await_approval(store, owner, run)
            approval = await store.get_approval(owner, run, aid)
            assert approval["action"]["purpose"] == "submission"
            assert approval["action"]["candidate_digest"] == freeze_candidate(cp.box).digest
            assert load_snapshot(cp.path).in_flight is None
            if decision != "expire":
                await service.decide(owner, run, aid, generation=1, state_version=version, allow=decision == "approve")
        actual = job.result()
        assert bool(actual.attempts) == (decision == "approve")
        assert not actual.passed  # 未修复的真实题目
        state = load_snapshot(cp.path)
        assert state.control_seq == 1 and state.in_flight is None
        assert state.cursor.confirmed_public["submission"] == actual
        assert (await store.get_attempt(owner, run))["control_seq"] == 0
        with pytest.raises(StoreError):
            await service.decide(owner, run, aid, generation=1, state_version=version, allow=True)

    # 未调用实时确认函数，重启只靠已落盘快照追认。
    await service.start()
    recovered = await store.get_attempt(owner, run)
    assert recovered["status"] == "interrupted"
    assert recovered["control_seq"] == 1 and recovered["checkpoint_seq"] == state.sequence
    assert (await store.get_approval(owner, run, aid))["status"] == "consumed"
    await service.shutdown()


@pytest.mark.parametrize("expected", ["denied", "timeout", "error"])
async def test_finished_snapshot_and_live_verdict_match_after_restart(tmp_path, expected):
    service, owner = service_at(tmp_path), uuid4().hex
    if expected == "error":
        # 与真实环境缺失依赖同因对照，未改动仓库不应被标为代码错误。
        repo = tmp_path / TASK.task_id
        shutil.copytree(TASK.repo_path, repo, ignore=shutil.ignore_patterns("errors.py"))
        service.repos[TASK.task_id] = repo
    row = await accept(service, owner)
    run = row["run_id"]
    async with checkpoint_at(service, row) as (_, control, save):
        if expected == "timeout":
            control.verifier.timeout_sec = 0.1
        async with asyncio.TaskGroup() as group:
            job = group.create_task(control.submit(1))
            aid, version = await await_approval(service.store, owner, run)
            await service.decide(owner, run, aid, generation=1, state_version=version, allow=expected != "denied")
        result = job.result()
        assert not result.passed and (expected != "error" or result.baseline_checked)
        live = RunOutcome()
        live.record_verification(public=control.state.final_public, hidden=None, reason=control.state.final_reason)
        frozen = save(stop=StopReason.VERIFIER_FAILED.value)
    await service.start()
    detail = await service.store.detail(owner, run)
    assert detail["status"] == "finished"
    assert detail["verification"]["public"] == live.verification.public == expected
    assert detail["verification"]["reason"] == result.reason
    assert detail["summary"]["environment_digest"] == frozen.delivery.environment_digest
    assert detail["summary"]["tests_digest"] == frozen.delivery.tests_digest
    await service.shutdown()


async def test_cancel_after_approval_before_dispatch_never_starts(tmp_path):
    service = service_at(tmp_path)
    owner = uuid4().hex
    row = await accept(service, owner)
    store, run = service.store, row["run_id"]
    async with checkpoint_at(service, row) as (cp, control, save):
        async with asyncio.TaskGroup() as group:
            job = group.create_task(control.policy.authorize(
                "run_pytest", PermissionLevel.HIGH_RISK, {"purpose": "limit", "target": "."},
            ))
            aid, version = await await_approval(store, owner, run)
            approved = await service.decide(owner, run, aid, generation=1, state_version=version, allow=True)
        assert job.result().allowed
        await service.cancel(owner, run, state_version=approved["state_version"])
        with pytest.raises(StoreError):
            save("limit")
        assert load_snapshot(cp.path).in_flight is None and cp.control_seq == 0
        assert (await store.get_approval(owner, run, aid))["status"] == "invalidated"
    await service.start()
    assert (await store.get_attempt(owner, run))["status"] == "cancelled"
    await service.shutdown()


@pytest.mark.parametrize("damage", ["replaced", "linked", "unmarked"])
async def test_restart_preserves_unowned_files_on_workspace_identity_failure(tmp_path, damage):
    service, owner = service_at(tmp_path), uuid4().hex
    row = await accept(service, owner)
    run = row["run_id"]
    async with checkpoint_at(service, row):
        pass
    scratch = AttemptScratch(service.checkpoint_path(run).parent, row)
    existing = tmp_path / "parser.py"
    shutil.copyfile(TASK.repo_path / "src/parser.py", existing)
    if damage == "unmarked":
        scratch.path.mkdir()
    else:
        scratch.create()
        if damage == "replaced":
            scratch.path.rename(tmp_path / "original")
            scratch.path.mkdir()
    target = scratch.path / existing.name
    if damage == "linked":
        os.link(existing, target)
    else:
        shutil.copyfile(existing, target)
    await service.start()
    state = await service.store.get_attempt(owner, run)
    assert state["status"] == "error" and state["reason"] == "WorkspaceCleanupError"
    assert target.read_bytes() == existing.read_bytes() == (TASK.repo_path / "src/parser.py").read_bytes()
    assert not await service.store.active_attempts()
    await service.shutdown()


async def test_completed_test_lost_before_save_requires_explicit_discard(tmp_path):
    service, owner = service_at(tmp_path), uuid4().hex
    row = await accept(service, owner)
    store, run = service.store, row["run_id"]
    async with checkpoint_at(service, row) as (cp, control, save):
        async with asyncio.TaskGroup() as group:
            job = group.create_task(control.policy.authorize(
                "run_pytest", PermissionLevel.HIGH_RISK, {"purpose": "submission", "target": "."},
            ))
            aid, version = await await_approval(store, owner, run)
            await service.decide(owner, run, aid, generation=1, state_version=version, allow=True)
        assert job.result().allowed
        pending = save("submission")
        assert pending.in_flight == "verification:submission" and pending.control_seq == 0
        actual = await control.verifier.verify()
        assert actual.attempts and not actual.passed
        # 外部检查确实已运行，但未发布结果。
    await service.start()
    lost = await store.get_attempt(owner, run)
    assert lost["status"] == "needs_reconciliation" and lost["operation"]["kind"] == "test"
    assert (await store.get_approval(owner, run, aid))["status"] == "started"
    version, op = lost["state_version"], lost["operation"]["id"]
    with pytest.raises(StoreError):
        await service.resolve(owner, run, op, generation=1, state_version=version, action="retry")
    resolved = await service.resolve(owner, run, op, generation=1, state_version=version, action="discard")
    assert resolved["status"] == "interrupted" and not resolved["control_seq"]
    with pytest.raises(StoreError):
        await service.resolve(owner, run, op, generation=1, state_version=version, action="discard")
    child = await store.resume_attempt(owner, run, uuid4().hex,
                                       state_version=resolved["state_version"], max_active=4)
    with SandboxWorkspace(TASK.repo_path) as box:
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, create_builtin_registry(box), None)
        next_cp = Checkpoint(cp.path, box, resume=True, binding_context=cp.binding_context)
        next_cp.discard_in_flight = pending.in_flight
        next_cp.resolution_seq = child["operation"]["seq"]
        with next_cp.lock:
            previous = next_cp.start(TASK.prompt, CFG, tools, messages, None)
            assert not previous.in_flight and load_snapshot(cp.path).in_flight
            new = next_cp.save(TASK.prompt, child["run_id"], previous.budget, previous.cursor, None)
    assert new.control_seq == next_cp.resolution_seq and not new.in_flight
    await service_at(tmp_path).start()
    recovered = await store.get_attempt(owner, child["run_id"])
    assert recovered["status"] == "interrupted" and recovered["control_seq"] == new.control_seq
    await service.shutdown()


def compete(directory, owner, cas, parent, barrier, result, release):
    def exit_at_workspace(root: Path):
        box = SandboxWorkspace.from_existing_dir(root, work_parent=root.parent.parent)
        with freeze_candidate(box).workspace() as verification:
            result.send(("winner", root, verification.root))
            release.wait(45)
            os._exit(73)

    async def run():
        # 创建入口传入整数 180，续跑入口将相同时限解析成浮点数。
        service = service_at(directory, exit_at_workspace, approval_timeout_sec=180.0)
        await service.start()
        # 两个独立进程的内存锁与读到的同一心跳都不能声明所有权。
        with threading.Lock():
            seen = await service.store.get_attempt(owner, parent["run_id"])
            result.send(("local", seen["heartbeat"], os.getpid()))
            barrier.wait(timeout=45)
            try:
                await service.store.resume_attempt(
                    owner, cas["run_id"], uuid4().hex, state_version=cas["state_version"], max_active=4,
                )
                result.send(("cas", 1))
            except StoreError as exc:
                assert exc.status_code == 409
                result.send(("cas", 0))
            barrier.wait(timeout=45)
            try:
                await service.resume(owner, parent["run_id"], state_version=parent["state_version"])
            except StoreError as exc:
                assert exc.status_code == 409
                result.send(("conflict", exc.status_code))
                return
            await asyncio.wait_for(asyncio.gather(*(job.worker for job in service._jobs.values())), timeout=60)
            raise AssertionError("获胜执行者未进入隔离目录")

    asyncio.run(run())


async def test_two_process_resume_reap_private_work_after_hard_exit(tmp_path):
    directory = tmp_path
    service, owner = service_at(directory), uuid4().hex
    parents = []
    for _ in range(2):
        row = await accept(service, owner)
        async with checkpoint_at(service, row):
            pass
        parents.append(row)
    await service.start()
    store = service.store
    cas, parent = [await store.get_attempt(owner, item["run_id"]) for item in parents]
    assert parent["checkpoint_seq"] == 1 and parent["status"] == "interrupted"
    changed = service_at(directory, approval_timeout_sec=181.0)
    await changed.start()
    with pytest.raises(StoreError) as drift:
        await changed.resume(owner, parent["run_id"], state_version=parent["state_version"])
    assert drift.value.status_code == 409
    assert len((await store.detail(owner, parent["run_id"]))["attempts"]) == 1
    await changed.shutdown()
    ctx = multiprocessing.get_context("spawn")
    barrier, release = ctx.Barrier(2), ctx.Event()
    channels = [ctx.Pipe(duplex=False) for _ in range(2)]
    children = [ctx.Process(target=compete, args=(directory, owner, cas, parent, barrier, w, release))
                for _, w in channels]
    for child in children:
        child.start()
    try:
        for _, w in channels:
            w.close()
        messages = []
        for r, _ in channels:
            for _ in range(3):
                assert await asyncio.to_thread(r.poll, 45)
                messages.append(r.recv())
        assert len({m[2] for m in messages if m[0] == "local"}) == 2
        assert len({m[1] for m in messages if m[0] == "local"}) == 1
        assert sum(m[1] for m in messages if m[0] == "cas") == 1
        assert sum(m[0] == "conflict" for m in messages) == 1
        [(root, verification)] = [(m[1], m[2]) for m in messages if m[0] == "winner"]
        run = parent["run_id"]
        latest = (await store.get_attempt(owner, run))["latest_run_id"]
        live = await store.get_attempt(owner, latest)
        scratch = AttemptScratch(service.checkpoint_path(run).parent, live)
        assert root.is_relative_to(scratch.path) and verification.is_relative_to(scratch.path)
        await service_at(directory).start()
        assert (await store.get_attempt(owner, latest))["status"] == "running"
        assert (root / "src/parser.py").is_file() and (verification / "src/parser.py").is_file()
    finally:
        release.set()
        for child in children:
            await asyncio.to_thread(child.join, 15)
            if child.is_alive():
                child.kill()
                child.join(timeout=10)
    assert sorted(p.exitcode for p in children) == [0, 73]
    assert root.exists() and verification.exists()
    started = perf_counter()
    await service_at(directory).start()
    print(f"entries local=2 heartbeat=2 cas=1 managed=1 recovery_ms={(perf_counter()-started)*1000:.2f}")
    assert (await store.get_attempt(owner, latest))["status"] == "interrupted"
    assert not scratch.path.exists() and not scratch.seal.exists()
    assert service.checkpoint_path(run).exists() and (TASK.repo_path / "src/parser.py").is_file()
    assert len((await store.detail(owner, run))["attempts"]) == 2
    await service.shutdown()

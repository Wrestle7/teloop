"""T03。同一次尝试获批后，在派发前单独改变候选字节或检查点序号。"""
import asyncio
import json
from uuid import uuid4

import pytest

from agent_harness.loop.checkpoint import Checkpoint, load_snapshot
from agent_harness.loop.engine import initial_context
from agent_harness.runtime import open_run
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.sandbox.patch import change_hashes, manifest_digest
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.server.approvals import ManagedPermissionPolicy
from agent_harness.server.managed_store import StoreError
from agent_harness.server.service import _Job, _scopes
from agent_harness.tools import create_builtin_registry
from agent_harness.tools.permissions import PermissionLevel
from tests.test_checkpoint_v2 import TASK, cursor_at_start
from tests.test_managed_service import accept, await_approval, checkpoint_at, service_at


async def approve_submission(service, owner, run, control):
    # 与 verify_public 的正常提交走相同审批。分开授权和派发，避免依赖轮询时序。
    args = {"target": ".", "purpose": "submission", "revision": control.state.revision,
            "timeout_retries": 1, "dependency_baseline": True, "original_tests": True}
    async with asyncio.TaskGroup() as group:
        job = group.create_task(control.policy.authorize("run_pytest", PermissionLevel.HIGH_RISK, args))
        aid, version = await await_approval(service.store, owner, run)
        decision = await service.decide(owner, run, aid, generation=1, state_version=version, allow=True)
    assert job.result().allowed
    approval = decision["approval"]
    assert approval["status"] == "approved" and approval["approval_id"] == aid
    action = approval["action"]
    assert action["generation"] == 1 and action["run_id"] == run
    assert action["purpose"] == "submission" and action["arguments_digest"] == manifest_digest(args)
    return decision


async def edit_parser(box, policy):
    path = "src/parser.py"
    before = (TASK.repo_path / path).read_bytes()
    old, new = 'cleaned.split("=")', 'cleaned.split("=", 1)'
    change = await create_builtin_registry(box).execute(
        ToolCall(id=uuid4().hex, name="edit_file", arguments_raw=json.dumps(
            {"path": path, "old_text": old, "new_text": new},
        )), permission_policy=policy,
    )
    assert change.ok, change.content
    assert (box.root / path).read_bytes() == before.replace(old.encode(), new.encode(), 1)
    assert (TASK.repo_path / path).read_bytes() == before


@pytest.mark.parametrize("drift", ["candidate", "sequence"])
async def test_same_generation_approval_rejects_drift_before_dispatch(tmp_path, drift):
    service, owner = service_at(tmp_path), uuid4().hex
    row = await accept(service, owner)
    store, run = service.store, row["run_id"]
    async with checkpoint_at(service, row) as (cp, control, save):
        snapshot = load_snapshot(cp.path)
        original = freeze_candidate(cp.box)
        decision = await approve_submission(service, owner, run, control)
        approved = decision["approval"]
        aid = approved["approval_id"]
        assert approved["action"]["candidate_digest"] == original.digest
        if drift == "candidate":
            await edit_parser(cp.box, control.policy)
        else:
            save()
        current = freeze_candidate(cp.box)
        assert current.baseline_digest == original.baseline_digest
        assert (current.digest != original.digest) == (drift == "candidate")
        assert cp.sequence == snapshot.sequence + int(drift == "sequence")
        before = load_snapshot(cp.path)
        assert before.cursor.closeout.revision == approved["action"]["revision"]
        assert before.control_seq == snapshot.control_seq == 0
        with pytest.raises(StoreError, match="待执行操作已不属于获批版本") as error:
            save("submission")
        assert error.value.status_code == 409
        with pytest.raises(StoreError, match="没有本次操作的授权凭据") as repeated:
            save("submission")
        assert repeated.value.status_code == 409
        # 用最新版本再提交同一审批，排除仅凭旧 state_version 被拒的情况。
        with pytest.raises(StoreError, match="审批已处理") as reused:
            await service.decide(owner, run, aid, generation=1, state_version=decision["state_version"], allow=True)
        assert reused.value.status_code == 409
        assert load_snapshot(cp.path) == before and before.in_flight is None
        assert not before.cursor.confirmed_public and before.cursor.closeout.public_runs == 0
        assert control.state.public_runs == 0 and not control.confirmed_public
        record = await store.get_attempt(owner, run)
        assert record["generation"] == 1 and record["state_version"] == decision["state_version"]
        assert record["control_seq"] == 0 and record["status"] == "running"
        assert (await store.get_approval(owner, run, aid))["status"] == "approved"
        events = [event["event_type"] for event in await store.events(owner, run)]
        assert events.count("approval_decided") == 1 and "approval_started" not in events
        # 拒绝派发后再次保存当前工作区，也不能把未启动的决定确认为已执行。
        durable = save()
        assert durable.control_seq == 0 and durable.file_hashes == change_hashes(dict(current.changes))
    await service.start()
    try:
        recovered = await store.get_attempt(owner, run)
        assert recovered["control_seq"] == 0 and recovered["status"] == "interrupted"
        assert recovered["checkpoint_seq"] == durable.sequence
        assert (await store.get_approval(owner, run, aid))["status"] == "invalidated"
    finally:
        await service.shutdown()


@pytest.mark.parametrize("point", ["approved", "cancelled", "claimed"])
async def test_recovery_keeps_unfinished_approval_unconsumed(tmp_path, point):
    service, owner = service_at(tmp_path), uuid4().hex
    row = await accept(service, owner)
    store, run = service.store, row["run_id"]
    async with checkpoint_at(service, row) as (cp, control, save):
        decision = await approve_submission(service, owner, run, control)
        approval = decision["approval"]
        aid = approval["approval_id"]
        if point == "cancelled":
            await service.cancel(owner, run, state_version=decision["state_version"])
            with pytest.raises(StoreError, match="取消") as denied:
                save("submission")
            assert denied.value.status_code == 409
            save()
        elif point == "claimed":
            save("submission")
            assert not cp.stage_control(approval["seq"])
            with pytest.raises(StoreError, match="没有本次操作的授权凭据"):
                save("submission")
        durable = load_snapshot(cp.path)
        assert durable.control_seq == 0 and not durable.cursor.confirmed_public
        assert durable.in_flight == ("verification:submission" if point == "claimed" else None)

    # 在结果发布前交还根锁。恢复不能自行重放已领取的动作，也不能沿用尚未领取的批准。
    await service.start()
    try:
        record = await store.get_attempt(owner, run)
        events = [event["event_type"] for event in await store.events(owner, run)]
        assert record["control_seq"] == 0 and events.count("approval_started") == int(point == "claimed")
        actual = await store.get_approval(owner, run, aid)
        if point == "claimed":
            assert record["status"] == "needs_reconciliation" and record["operation"]["kind"] == "test"
            assert actual["status"] == "started"
        else:
            assert record["status"] == ("cancelled" if point == "cancelled" else "interrupted")
            assert actual["status"] == "invalidated"
    finally:
        await service.shutdown()


async def test_preapproved_submission_creates_no_control_command(tmp_path):
    service, owner, run = service_at(tmp_path), uuid4().hex, uuid4().hex
    store = service.store
    await store.init()
    request = {"repo_alias": TASK.task_id, "task": TASK.prompt, "pytest_scopes": ["submission"]}
    fingerprint = manifest_digest({"action": "create", "request": request})
    spec, digest = await service._spec(request, run, run, resume=False)
    row, created = await store.create_attempt(
        owner, run, key=uuid4().hex, fingerprint=fingerprint, request=request, config_digest=digest, max_active=1,
    )
    assert created
    async with open_run(spec) as session:
        cp = Checkpoint(spec.checkpoint_path, session.sandbox, resume=False)
        job = _Job(row, spec, cp.lock)
        policy = ManagedPermissionPolicy(
            store, row, scopes=_scopes(row["request"]), commands=spec.allow_commands,
            timeout=10, write_guard=None, check_cancel=job.check_cancel,
        )
        policy.attach(cp)
        messages, tools, *_ = await initial_context(spec.config, spec.task, session.registry, None)
        cursor, budget = cursor_at_start(messages), BudgetState()
        with cp.lock:
            cp.start(spec.task, spec.config, tools, messages, None)
            cp.save(spec.task, run, budget, cursor, None)
            decision = await policy.authorize(
                "run_pytest", PermissionLevel.HIGH_RISK, {"purpose": "submission", "target": "."},
            )
            assert decision.allowed and not decision.requires_confirmation
            pending = cp.save(spec.task, run, budget, cursor, None, in_flight="verification:submission")
            result = await session.verifier.verify()
            assert result.attempts and result.candidate_digest == freeze_candidate(cp.box).digest
            cursor.confirmed_public["submission"] = result
            saved = cp.save(spec.task, run, budget, cursor, None)
            assert pending.control_seq == saved.control_seq == 0
    await store.sync_checkpoint(run, 1, saved)
    assert not (await store.detail(owner, run))["approvals"]
    assert not await store.read(lambda db: db.execute("SELECT 1 FROM run_commands").fetchone())

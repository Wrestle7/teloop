"""在真实工作树、pytest 和操作系统文件锁上核对检查点提交顺序。"""
import asyncio
import json
import os
from pathlib import Path
import threading

from filelock import Timeout
import pytest

from agent_harness.closeout import Requirement
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import load_benchmark_tasks
from agent_harness.loop.checkpoint import Checkpoint, Cursor, SnapshotV2, checkpoint_lock, load_snapshot
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.coverage import verify_requirements
from agent_harness.loop.engine import initial_context
from agent_harness.loop.verifier import PytestCompletionVerifier
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.tools import AutoApprovePolicy, InteractivePermissionPolicy, create_builtin_registry
from agent_harness.trace import JsonlTraceWriter, read_trace


ROOT = Path(__file__).resolve().parents[1]
TASK = next(t for t in load_benchmark_tasks(ROOT / "benchmarks") if t.task_id == "task_02_ini_parser")
NODE = "tests/test_parser.py::test_basic_sections_and_comments"
CFG = AgentConfig(enable_plan_tool=False, enable_memory=False)


def public_call():
    return ToolCall(id=NODE, name="run_pytest", arguments_raw=json.dumps({"target": NODE}))


def cursor_at_start(messages):
    return Cursor(messages=messages, turns=[], reads=[], plan_only=0, ranges={}, redundant={},
                  rejections=0, failed_calls=set(), edited=False, failures=[])


async def test_control_ack_waits_until_authorized_pytest_result_is_durable(tmp_path):
    file = tmp_path / "control.json"
    acks = []

    def persisted(seq):
        state = load_snapshot(file)
        assert state.control_seq == seq and state.in_flight is None
        assert state.cursor.messages[-1]["role"] == "tool"
        acks.append(seq)

    with SandboxWorkspace(TASK.repo_path) as box:
        registry = create_builtin_registry(box)
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, registry, None)
        checkpoint = Checkpoint(file, box, resume=False, on_control_persisted=persisted)
        with checkpoint.lock:
            checkpoint.start(TASK.prompt, CFG, tools, messages, None)
            with pytest.raises(Timeout):
                with checkpoint_lock(file.with_name(file.name + ".v2")):
                    pytest.fail("两种入口必须共用根任务锁")
            cursor = cursor_at_start(messages)
            budget = BudgetState()
            checkpoint.save(TASK.prompt, TASK.task_id, budget, cursor, None)
            call = public_call()

            def authorized():
                assert checkpoint.stage_control(1)
                assert not checkpoint.stage_control(1)
                checkpoint.save(TASK.prompt, TASK.task_id, budget, cursor, None, in_flight=call.name)
                state = load_snapshot(file)
                assert state.in_flight == call.name and state.control_seq == 0
                assert not acks

            result = await registry.execute(call, permission_policy=AutoApprovePolicy(), before_execute=authorized)
            assert result.ok and not acks
            cursor.messages.append({"role": "tool", "tool_call_id": call.id, "content": result.content})
            checkpoint.save(TASK.prompt, TASK.task_id, budget, cursor, None)
            assert acks == [1]
            assert not list(tmp_path.glob(".checkpoint-*"))

    with SandboxWorkspace(TASK.repo_path) as box:
        registry = create_builtin_registry(box)
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, registry, None)
        checkpoint = Checkpoint(file, box, resume=True, on_control_persisted=persisted)
        with checkpoint.lock:
            saved = checkpoint.start(TASK.prompt, CFG, tools, messages, None)
            assert isinstance(saved, SnapshotV2) and saved.control_seq == 1 and saved.sequence == 3
            assert not checkpoint.stage_control(1)
            assert saved.cursor.messages[-1]["content"] == result.content
            assert acks == [1]


async def test_pending_interactive_approval_is_not_a_started_command():
    entered = threading.Event()
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as reader, SandboxWorkspace(TASK.repo_path) as box:
        registry = create_builtin_registry(box)
        started = threading.Event()

        def read_decision(_prompt):
            entered.set()
            return reader.readline()

        policy = InteractivePermissionPolicy(input_fn=read_decision, confirm_timeout_sec=10)
        request = asyncio.create_task(registry.execute(public_call(), permission_policy=policy,
                                                       before_execute=started.set))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert not started.is_set()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            os.close(write_fd)
        assert not started.is_set()
        denied = await registry.execute(public_call(), permission_policy=AutoApprovePolicy(
            allowed_high_risk_tools=frozenset()), before_execute=started.set)
        assert denied.error_type == "permission_denied" and not started.is_set()
        granted = await registry.execute(public_call(), permission_policy=AutoApprovePolicy(),
                                         before_execute=started.set)
        assert granted.ok and started.is_set()


@pytest.mark.parametrize("allowed", [False, True])
async def test_public_and_mapped_commands_marked_only_after_grant(tmp_path, allowed):
    with SandboxWorkspace(TASK.repo_path) as box:
        box.freeze_baseline()
        policy = AutoApprovePolicy(allowed_high_risk_tools=frozenset({"run_pytest"} if allowed else ()))
        controller = CompletionController(CFG, TASK.prompt, box, PytestCompletionVerifier(box), policy,
                                          JsonlTraceWriter(tmp_path, TASK.task_id))
        checks = []
        controller.before_action = checks.append
        public = await controller.verify_public(1, "submission")
        assert bool(public.attempts) == allowed
        item = Requirement(id=TASK.task_id, text=TASK.title, tests=(NODE,), instances=(NODE,))
        evidence, ran = await verify_requirements(box, (item,), 0, 1, policy, 30,
                                                  before_execute=checks.append)
        assert ran == allowed
        assert (evidence[TASK.task_id].status == "verified") == allowed
        assert checks == (["submission", "coverage"] if allowed else [])


async def test_publish_failure_stops_dispatch_and_control_ack(tmp_path):
    file = tmp_path / "checkpoint.json"
    acks = []
    trace = JsonlTraceWriter(tmp_path, TASK.task_id)
    with SandboxWorkspace(TASK.repo_path) as box:
        registry = create_builtin_registry(box)
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, registry, None)
        checkpoint = Checkpoint(file, box, resume=False, on_control_persisted=acks.append)
        with checkpoint.lock:
            checkpoint.start(TASK.prompt, CFG, tools, messages, None)
            # 真实同名目录阻止原子发布，验证持久化错误没有被翻译成工具错误。
            file.mkdir()
            assert checkpoint.stage_control(1)

            def write_marker():
                checkpoint.save(TASK.prompt, TASK.task_id, BudgetState(), cursor_at_start(messages),
                                None, in_flight="run_pytest")

            with pytest.raises(OSError):
                await registry.execute(public_call(), permission_policy=AutoApprovePolicy(),
                                       trace=trace, before_execute=write_marker)
            assert checkpoint.sequence == checkpoint.control_seq == 0 and not acks
            assert [e.event_type for e in read_trace(trace.path)] == ["permission_check"]
            assert not list(tmp_path.glob(".checkpoint-*"))


async def test_stale_attempt_cannot_reacquire_lock_and_overwrite_new_generation(tmp_path):
    file = tmp_path / "checkpoint.json"
    with SandboxWorkspace(TASK.repo_path) as first, SandboxWorkspace(TASK.repo_path) as second:
        registry = create_builtin_registry(first)
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, registry, None)
        cursor, budget = cursor_at_start(messages), BudgetState()
        old = Checkpoint(file, first, resume=False)
        with old.lock:
            old.start(TASK.prompt, CFG, tools, messages, None)
            old.save(TASK.prompt, TASK.task_id, budget, cursor, None)
        new = Checkpoint(file, second, resume=True)
        with new.lock:
            restored = new.start(TASK.prompt, CFG, tools, messages, None)
            new.save(TASK.prompt, TASK.task_id + "-resume", restored.budget, restored.cursor, None)
        latest = file.read_bytes()
        with old.lock, pytest.raises(RuntimeError, match="旧状态"):
            old.save(TASK.prompt, TASK.task_id, budget, cursor, None)
        assert file.read_bytes() == latest
        saved = load_snapshot(file)
        assert saved.root_run_id == saved.parent_run_id == TASK.task_id
        assert saved.run_id == TASK.task_id + "-resume"


async def test_resume_binds_actual_authorization(tmp_path):
    file = tmp_path / "policy.json"
    with SandboxWorkspace(TASK.repo_path) as box:
        registry = create_builtin_registry(box)
        messages, tools, *_ = await initial_context(CFG, TASK.prompt, registry, None)
        original = AutoApprovePolicy(allowed_high_risk_tools=frozenset())
        authorized = AutoApprovePolicy()
        ck = Checkpoint(file, box, resume=False)
        with ck.lock:
            ck.start(TASK.prompt, CFG, tools, messages, None,
                     policy={"allowed_tools": sorted(original.allowed_high_risk_tools)})
            ck.save(TASK.prompt, TASK.task_id, BudgetState(), cursor_at_start(messages), None)
        ck = Checkpoint(file, box, resume=True)
        with ck.lock, pytest.raises(ValueError, match="配置"):
            ck.start(TASK.prompt, CFG, tools, messages, None,
                     policy={"allowed_tools": sorted(authorized.allowed_high_risk_tools)})

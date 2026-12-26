"""在真实题库上检查 CLI、v1 和批量评测的运行边界，不启动模型。"""
import asyncio
import json
from pathlib import Path

import pytest

from agent_harness.cli import build_cli_spec
from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig, SandboxMode
from agent_harness.evals.runner import build_trial_spec, load_benchmark_tasks
from agent_harness.runtime import RunSpec, open_run
from agent_harness.schemas import ToolCall
from agent_harness.server.app import RunStreamRequest, build_web_spec, resolve_allowed_repo
from agent_harness.tools.permissions import PermissionLevel


BENCHMARKS = Path(__file__).resolve().parents[1] / "benchmarks"


@pytest.fixture
def task():
    return next(t for t in load_benchmark_tasks(BENCHMARKS) if t.task_id == "task_02_ini_parser")


def web_spec(task, config, **options):
    request = RunStreamRequest(repo_path=str(task.repo_path), task=task.prompt, **options)
    repo = resolve_allowed_repo(request.repo_path, (BENCHMARKS,))
    return build_web_spec(request, config=config, repo_dir=repo, run_id=task.task_id)


@pytest.mark.parametrize("mcp", [False, True])
async def test_three_adapters_apply_the_same_contract(task, tmp_path, mcp):
    cfg = AgentConfig(
        trace_dir=tmp_path, memory_file=tmp_path / "lessons.jsonl", max_steps=6,
        closeout=CloseoutConfig(coverage=True), enable_plan_tool=not mcp, enable_memory=not mcp,
    )
    specs = (
        build_cli_spec(cfg, task.repo_path, task.prompt, auto_approve_pytest=True, use_mcp=mcp),
        web_spec(task, cfg, use_mcp=mcp),
        build_trial_spec(config=cfg, task=task, run_id=task.task_id, use_mcp=mcp),
    )
    assert [spec.source for spec in specs] == ["cli", "web", "eval"]
    assert (task.repo_path / "hidden_tests").is_dir()
    contracts = []
    for spec in specs:
        async with open_run(spec) as session:
            root = session.sandbox.root
            assert session.loop is None and root != task.repo_path
            assert not (root / "hidden_tests").exists()
            assert session.verifier.sandbox is session.registry.workspace is session.sandbox
            assert session.verifier.timeout_sec == cfg.tool_timeout_sec
            assert not session.verifier.development
            assert (session.plan_state is not None) == cfg.enable_plan_tool
            assert (session.memory_bundle is not None) == cfg.enable_memory
            public = session.effective_config()
            assert public.pop("source") == spec.source
            assert public.pop("binding_digest") == spec.binding_digest
            assert public["provider"] == cfg.provider and public["model"] == cfg.model
            assert public["requirements_count"] == len(cfg.closeout.checklist(task.prompt)) > 0
            assert public["max_steps"] == cfg.max_steps
            assert ("update_plan" in public["tools"]) == cfg.enable_plan_tool
            assert not {"create_file", "run_command"}.intersection(public["tools"])
            assert public["permissions"] == {s.name: s.permission_level.value for s in session.registry.list_specs()}
            contracts.append((public, session.registry.to_openai_tools(), session.verifier.snapshot.file_hashes))

            read = ToolCall(id="read", name="read_file", arguments_raw=json.dumps({"path": "src/parser.py"}))
            output = await session.registry.execute(read, permission_policy=session.policy)
            assert output.ok and "def parse_ini(" in output.content
            assert bool(session.registry.get("read_file").input_schema) == mcp
            authorize = session.policy.authorize
            for path in ("tests/test_parser.py", "task.json"):
                assert not (await authorize("edit_file", PermissionLevel.WORKSPACE_WRITE, {"path": path})).allowed
            assert (await authorize("edit_file", PermissionLevel.WORKSPACE_WRITE, {"path": "src/parser.py"})).allowed
            assert (await authorize("run_pytest", PermissionLevel.HIGH_RISK, {})).allowed
            assert not (await authorize("run_command", PermissionLevel.HIGH_RISK, {})).allowed
            if not mcp:
                result = await session.verifier.verify()
                assert result.reason == "pytest_failed" and result.exit_code == 1
                assert "test_preserves_equals_signs_in_values" in result.output
        assert not root.exists()
    assert contracts[0] == contracts[1] == contracts[2]


def test_spec_owns_nested_settings_and_redacts_public_data(task, tmp_path):
    cfg = AgentConfig(trace_dir=tmp_path, memory_file=tmp_path / "lessons.jsonl")
    original = cfg.active_profile
    spec = build_cli_spec(cfg, task.repo_path, task.prompt)
    digest = spec.binding_digest
    cfg.profiles.clear()
    spec.config.profiles.clear()
    assert spec.config.active_profile == original
    assert spec.binding_digest == digest
    public = json.dumps(spec.public_config(), ensure_ascii=False)
    for private in (original.base_url, "api_key", "trace_dir", "memory_file", task.prompt, tmp_path.name):
        assert private not in public


def test_service_enforces_real_limits_even_after_model_copy(task):
    config = AgentConfig(max_steps=7, sandbox_mode=SandboxMode.DOCKER)
    limited = web_spec(task, config, max_steps=4, enable_plan=False)
    assert limited.config.max_steps == 4 and not limited.config.enable_plan_tool
    assert config.max_steps == 7 and config.enable_plan_tool
    with pytest.raises(ValueError, match="max_steps"):
        web_spec(task, config, max_steps=8)
    with pytest.raises(ValueError, match="Docker"):
        web_spec(task, config, sandbox_mode=SandboxMode.LOCAL)
    with pytest.raises(ValueError):
        web_spec(task, config.model_copy(update={"max_cost_usd": float("inf")}))
    with pytest.raises(ValueError):
        RunSpec.create(source="web", repo=task.repo_path, task=task.prompt, config=config,
                       overrides={"max_cost_usd": config.max_cost_usd * 2})


async def test_mcp_cancelled_scope_releases_copy_and_cannot_restart(task, tmp_path):
    spec = web_spec(task, AgentConfig(trace_dir=tmp_path), use_mcp=True)
    ready = asyncio.get_running_loop().create_future()

    async def hold():
        async with open_run(spec) as session:
            ready.set_result((session, session.sandbox.root))
            await asyncio.Event().wait()

    running = asyncio.create_task(hold())
    try:
        done, _ = await asyncio.wait((ready, running), timeout=45, return_when=asyncio.FIRST_COMPLETED)
        if running in done:
            await running
        assert ready in done
        session, root = ready.result()
        assert root.is_dir() and session.registry.get("read_file").input_schema
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, timeout=15)
    assert not root.exists()
    with pytest.raises(RuntimeError):
        await session.run()

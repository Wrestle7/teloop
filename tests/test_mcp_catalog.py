"""在真实子进程、独立公开副本和原子检查点上验证权限、参数模式和工具清单。"""
import asyncio
import json
from pathlib import Path
import shutil
import sys
from uuid import uuid4

import pytest

from agent_harness.config import AgentConfig
from agent_harness.loop.checkpoint import Checkpoint, Cursor
from agent_harness.loop.engine import initial_context
from agent_harness.runtime import RunSpec, open_run
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.server.projection import TraceProjector
from agent_harness.server.storage import SQLiteRunStore
from agent_harness.tools.mcp_catalog import MCPServer, load_mcp_config, mcp_capabilities, resolve_mcp_servers
from agent_harness.tools.mcp_client import child_environment, mcp_directory
from agent_harness.trace import JsonlTraceWriter
from tests.test_mcp_startup import process_exists


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "benchmarks/task_01_rate_limiter"
TASK = json.loads((REPO / "task.json").read_text(encoding="utf8"))["prompt"]
SOURCE = "src/limiter.py"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 工作目录句柄的释放语义")
async def test_temporary_mcp_directory_waits_for_real_cwd_release(tmp_path):
    child = None
    try:
        async with mcp_directory("locked-", tmp_path) as home:
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-I", "-u", "-X", "utf8", "-c", "import os, sys; print(os.getcwd()); sys.stdin.read()",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, cwd=home, env=child_environment(home),
            )
            cwd = await asyncio.wait_for(child.stdout.readline(), timeout=10)
            assert Path(cwd.decode("utf8").strip()) == home
            with pytest.raises(PermissionError) as busy:
                home.rmdir()
            assert busy.value.winerror == 32
            asyncio.get_running_loop().call_later(0.08, child.stdin.close)
        assert not home.exists()
    finally:
        if child:
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), timeout=10) == 0


@pytest.fixture
def files(tmp_path):
    entry = shutil.copy2(Path(__file__).with_name("_mcp_catalog_reader.py"), tmp_path)
    (tmp_path / "limits.json").write_text(json.dumps({"max_lines": 40}), encoding="utf8")
    raw = dict(id="docs", command=sys.executable, args=["-I", str(entry), "{workspace}", str(tmp_path)],
               permissions={"read_file": "read_only", "process_info": "read_only"})
    config = tmp_path / "catalog.json"
    config.write_text(json.dumps({"servers": [raw]}), encoding="utf8")
    return config, raw


def test_explicit_grants_registration_and_selection(files):
    path, raw = files
    catalog = load_mcp_config(path)
    assert not resolve_mcp_servers(catalog, [])
    assert resolve_mcp_servers(catalog, ["docs"]) == catalog
    assert MCPServer.model_validate(catalog[0].model_dump(mode="python")) == catalog[0]
    for names in (["docs", "docs"], ["undeclared"]):
        with pytest.raises(ValueError):
            resolve_mcp_servers(catalog, names)
    for permission in ({"run_pytest": "read_only"}, {"edit_file": "read_only"},
                       {"read_file": "workspace_write"}, {"read_file": "high_risk"}):
        with pytest.raises(ValueError):
            MCPServer.model_validate(dict(raw, permissions=permission))
    with pytest.raises(ValueError):
        MCPServer.model_validate(dict(raw, env={"PYTHONPATH": str(path)}))
    for arg in ("--config=.env", "test_hidden.py", "hidden_tests/test_hidden.py", "--token", "--eval"):
        with pytest.raises(ValueError):
            MCPServer.model_validate(dict(raw, args=[*raw["args"], arg]))
    path.write_text(json.dumps({"servers": [raw, raw]}), encoding="utf8")
    with pytest.raises(ValueError):
        load_mcp_config(path)


async def test_launcher_drift_and_explicit_source_paths_fail_before_launch(tmp_path, files):
    path, raw = files
    config = AgentConfig(trace_dir=tmp_path, enable_memory=False)

    async def attempt(server):
        spec = RunSpec.create(source="cli", repo=REPO, task=TASK, config=config, mcp_servers=(server,))
        async with open_run(spec):
            pytest.fail("登记错误时不应建立会话")

    for arg in (str(REPO), str(REPO.parent), "--root=" + str(REPO / "src")):
        invalid = MCPServer.model_validate(dict(raw, args=[*raw["args"], arg]))
        with pytest.raises(ValueError, match="原始仓库"):
            await attempt(invalid)
    server, = load_mcp_config(path)
    Path(server.args[1]).rename(tmp_path / "moved.py")
    with pytest.raises(ValueError, match="入口与登记时不同"):
        await attempt(server)


async def test_real_probe_namespace_calls_visibility_and_retention(tmp_path, files):
    _, raw = files
    public = MCPServer.model_validate(dict(raw, id="public", permissions={"read_file": "read_only"}))
    servers = (MCPServer.model_validate(raw), public)
    declared = await mcp_capabilities(servers)
    assert all(item["registered"] and item["available"] is None and not item["probed"] for item in declared)
    probe = await mcp_capabilities((public,), probe=True, work_parent=tmp_path, timeout_sec=35)
    assert all(item["available"] and item["probed"] for item in probe)
    assert probe[1]["tools"] == ["mcp__public__read_file"]
    owner, uid = uuid4().hex, uuid4().hex
    spec = RunSpec.create(source="managed", repo=REPO, task=TASK, run_id=uid,
                          config=AgentConfig(trace_dir=tmp_path, tool_timeout_sec=35), mcp_servers=servers)
    store = SQLiteRunStore(tmp_path / "history.db")
    await store.init()
    await store.create_attempt(owner, uid, key=uuid4().hex, fingerprint=spec.binding_digest,
                               request={"_effective": spec.public_config()}, config_digest=spec.binding_digest,
                               max_active=1)
    trace = JsonlTraceWriter(tmp_path, uid)
    projector = TraceProjector(store, uid, 1, tmp_path)
    async with open_run(spec, work_parent=tmp_path) as session:
        async def execute(name, **args):
            call = ToolCall(id=uuid4().hex, name=name, arguments_raw=json.dumps(args))
            return await session.registry.execute(call, permission_policy=session.policy, trace=trace)

        trace.write_event(0, "run_started", {"runtime": session.effective_config()})
        assert not session.registry.get("mcp__public__process_info")
        assert session.registry.get("read_file").mcp_server_id is None
        target = public.alias("read_file")
        assert (await execute(target, path=SOURCE, head=41)).error_type == "validation_error"
        for path in ("hidden_tests", "../", str(REPO), ".env", "tests/../../src/limiter.py",
                     "test_hidden.py", ".npmrc", "secrets.json", "credentials.json"):
            assert (await execute(target, path=path)).error_type == "path_violation"
        await projector.flush()
        assert not any(s["called"] for s in (await store.detail(owner, uid))["mcp_servers"])
        info = await execute("mcp__docs__process_info")
        assert info.ok, info.error_type
        process = json.loads(info.content)
        assert process["pid"] > 0 and process["private_home"]
        assert process_exists(process["pid"])
        assert not process["private_files"] and not process["private_env"]
        baseline = (REPO / SOURCE).read_text(encoding="utf8").splitlines()
        results = await asyncio.gather(*(execute(s.alias("read_file"), path=SOURCE, head=40) for s in servers))
        assert all(r.ok and r.content.splitlines() == baseline[:40] for r in results)
        changed = await execute("edit_file", path=SOURCE, old_text="> self.max_requests:", new_text=">= self.max_requests:")
        assert changed.ok
        updated = await execute(target, path=SOURCE, head=40)
        assert updated.content.splitlines() == (session.sandbox.root / SOURCE).read_text(encoding="utf8").splitlines()[:40]
        assert updated.content.splitlines() != baseline[:40]
    assert not list(tmp_path.glob("teloop-mcp-*"))
    assert not process_exists(process["pid"])
    assert (REPO / SOURCE).read_text(encoding="utf8").splitlines() == baseline
    await projector.close()
    await store.cancel(owner, uid)
    await store.transition(uid, 1, "cancelled")
    visible = await store.detail(owner, uid)
    assert all(server["loaded"] == server["called"] for server in visible["mcp_servers"])
    assert len(visible["mcp_servers"]) == 2
    assert str(tmp_path) not in str(visible)
    await store.trim_events(owner, uid, through=visible["last_seq"])
    assert (await store.detail(owner, uid))["mcp_servers"] == visible["mcp_servers"]


async def test_real_changed_schema_rejects_resume_with_identical_admin_command(tmp_path, files):
    path, _ = files
    catalog = load_mcp_config(path)
    cfg = AgentConfig(trace_dir=tmp_path, enable_memory=False, tool_timeout_sec=35)
    checkpoint = tmp_path / "resume.json"
    schemas = []
    async def bind(resume):
        spec = RunSpec.create(source="cli", repo=REPO, task=TASK, config=cfg, checkpoint_path=checkpoint,
                              resume=resume, mcp_servers=catalog)
        async with open_run(spec) as session:
            spec_args = session.registry.get("mcp__docs__read_file").input_schema
            schemas.append(spec_args["properties"]["head"]["maximum"])
            messages, tools, *_ = await initial_context(cfg, TASK, session.registry, session.memory_bundle)
            cp = Checkpoint(checkpoint, session.sandbox, resume=resume, binding_context=session.effective_config(binding=True))
            with cp.lock:
                prior = cp.start(TASK, cfg, tools, messages, session.plan_state)
                if resume:
                    assert prior and not prior.budget.physical_requests
                else:
                    cursor = Cursor(messages=messages, turns=[], reads=[], plan_only=0, ranges={}, redundant={},
                                    rejections=0, failed_calls=set(), edited=False, failures=[])
                    cp.save(TASK, uuid4().hex, BudgetState(), cursor, session.plan_state)
    await bind(False)
    await bind(True)
    (tmp_path / "limits.json").write_text(json.dumps({"max_lines": 20}), encoding="utf8")
    with pytest.raises(ValueError, match="配置发生变化"):
        await bind(True)
    assert schemas == [40, 40, 20]

"""用项目自身的源码、真实任务、复核经验和原始脱敏轨迹检查 P1/P2。"""
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4

import httpx
import pytest

from agent_harness.loop.evidence import EvidenceBook
from agent_harness.loop.explorer import exploration_tools
from agent_harness.memory import FailureMemoryStore, LightweightMemoryManager
from agent_harness.memory.ablation import ablated_lesson
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.schemas import ToolCall
from agent_harness.tools import create_builtin_registry
from agent_harness.tools.permissions import DenyHighRiskPolicy
from agent_harness.tools.repository import RepositoryIndex, register_index
from agent_harness.tools.skills import discover_skills, register_skills, select_skills
from scripts.client_behavior import actions
from scripts.compare_mcp import ready_mcp
from scripts.trace_review import published_lessons


ROOT = Path(__file__).resolve().parents[1]
REAL = ROOT / "benchmarks_real"
SMALL = ROOT / "benchmarks/task_09_kv_transaction"
EXAMPLES = ROOT / "examples/project"


def tool(tool_name, **args):
    return ToolCall(name=tool_name, arguments_raw=json.dumps(args), id=uuid4().hex)


def prompt(key):
    tasks = json.loads((REAL / "manifest.json").read_text(encoding="utf8"))
    return next(t["prompt"] for t in tasks if t["id"] == "task_real_" + key)


def test_graph_resolves_package_exports_and_rejects_unqualified_ambiguity():
    index = RepositoryIndex(ROOT / "src").refresh()
    symbol = "agent_harness.memory.LightweightMemoryManager"
    refs = index.references(symbol, 50, qualified=True)
    assert "agent_harness.memory.store.LightweightMemoryManager" in refs
    assert "call agent_harness/runtime/executor.py:" in refs
    executor = "agent_harness.runtime.executor.open_run"
    adapters = {"agent_harness/cli.py", "agent_harness/server/app.py", "agent_harness/evals/runner.py"}
    memory_calls = [r for r in index.graph.refs[index.graph.resolve(symbol)] if r.kind == "call"]
    assert [r.caller for r in memory_calls if r.path == "agent_harness/runtime/executor.py"] == [executor]
    assert not any(r.path in adapters for r in memory_calls)

    exported = "agent_harness.runtime.open_run"
    assert index.graph.resolve(exported) == executor
    calls = [r for r in index.graph.refs[executor] if r.kind == "call" and r.path in adapters]
    assert sorted(r.path for r in calls) == sorted(adapters)
    for ref in calls:
        module = ref.path.removesuffix(".py").replace("/", ".")
        assert index.graph.aliases[module + ".open_run"] == exported

    assert "未合并引用" in index.references("__init__", 10, qualified=True)
    refs = index.references("AgentLoop._run_impl", 50, qualified=True)
    assert "AgentLoop.run -> agent_harness.loop.engine.AgentLoop._run_impl" in refs
    assert "agent_harness.loop.explorer.explore" in refs


async def test_graph_registered_tools_follow_edits_in_isolated_workspace():
    with SandboxWorkspace(SMALL) as box:
        reg = create_builtin_registry(box)
        index = RepositoryIndex(box.root)
        register_index(reg, index, "graph")
        explorer = exploration_tools(reg)
        assert explorer.get("edit_file") is None
        call = tool("repo_map", query="TransactionalKV.savepoint")
        result = await explorer.execute(call, permission_policy=DenyHighRiskPolicy())
        assert result.ok and "src/store.py" in result.content and "TransactionalKV.savepoint" in result.content
        reference = tool("find_references", symbol="TransactionalKV.savepoint")
        ref = await explorer.execute(reference, permission_policy=DenyHighRiskPolicy())
        assert ref.ok and "def src/store.py:" in ref.content
        file = box.resolve_path("src/store.py", must_exist=True)
        file.write_text("\n" + file.read_text(encoding="utf8"), encoding="utf8")
        changed = await explorer.execute(reference, permission_policy=DenyHighRiskPolicy())
        assert changed.ok and changed.content != ref.content


async def test_evidence_binds_to_real_tool_output_and_drops_unseen_positions():
    with SandboxWorkspace(SMALL) as box:
        explorer = exploration_tools(create_builtin_registry(box))
        ledger = EvidenceBook(box)
        call = tool("read_file", path="src/store.py", start_line=13, end_line=25)
        doc = await explorer.execute(call, permission_policy=DenyHighRiskPolicy())
        assert doc.ok
        ids = ledger.observe(call, doc.content)
        assert ids and ledger.items[ids[0]].location == "src/store.py:13-25"
        search = tool("grep", pattern="class TransactionalKV", path="src")
        found = await explorer.execute(search, permission_policy=DenyHighRiskPolicy())
        assert found.ok and ledger.observe(search, found.content)
        # 异常退出没有可解析的模型摘要，退回真实观察的位置。
        message, record = ledger.handoff("")
        assert record["fallback"] == "invalid_brief" and "src/store.py:13-25" in message
        assert "class TransactionalKV" not in message and len(message) <= 1200
        assert record["cited"][ids[0]]["call_id"] == call.id


async def test_skill_selection_and_read_only_notes(tmp_path):
    shutil.copytree(EXAMPLES / "skills", tmp_path / "skills")
    with SandboxWorkspace(tmp_path) as box:
        entries = discover_skills(box.root)
        assert len(entries) == 4
        assert not select_skills(entries, prompt("01"))
        selected = select_skills(entries, prompt("15"))
        assert list(selected) == ["archive-contents"]
        reg = create_builtin_registry(box)
        overview = register_skills(reg, selected)
        name = next(iter(selected))
        assert "inventory.md" not in overview
        body = await reg.execute(tool("load_skill", name=name), permission_policy=DenyHighRiskPolicy())
        assert body.ok and "inventory.md" in body.content and "归档内容盘点" not in body.content
        call = tool("load_skill", name=name, reference="inventory.md")
        result = await reg.execute(call, permission_policy=DenyHighRiskPolicy())
        assert result.ok and "归档内容盘点" in result.content
        for ref in ("../SKILL.md", "call-chain.md"):
            denied = await reg.execute(tool("load_skill", name=name, reference=ref),
                                       permission_policy=DenyHighRiskPolicy())
            assert not denied.ok
        note = selected[name].path.parent / "references/inventory.md"
        note.write_bytes(note.read_bytes() + b"\n")
        assert not (await reg.execute(call, permission_policy=DenyHighRiskPolicy())).ok


def test_real_review_bank_and_deprecation(tmp_path):
    retired_id = "exception-display-cycle"
    current, sources = published_lessons(REAL, set(), extended=True)
    retired, _ = published_lessons(REAL, {retired_id}, extended=True)
    assert len(current) == len(sources) == 5
    a = FailureMemoryStore(tmp_path / "active.jsonl")
    b = FailureMemoryStore(tmp_path / "retired.jsonl")
    for key, entry in current.items():
        assert entry.source_task == sources[key] and entry.source_run and entry.review_sha256
        a.append(entry)
        b.append(retired[key])
    assert ablated_lesson(a.path, b.path) == retired_id
    with pytest.raises(ValueError, match="一条"):
        ablated_lesson(a.path, a.path)
    manager = LightweightMemoryManager(memory_file=a.path, tag_pairs=True)
    origin = manager.load_for_task(repo_root=SMALL, task=prompt("13"), repo_label="task_real_13")
    assert retired_id in origin.source_excluded_ids
    dest = dict(repo_root=SMALL, task=prompt("10"), repo_label="task_real_10")
    assert retired_id in [c.lesson.id for c in manager.load_for_task(**dest).selected_lessons]
    a.append(retired[retired_id])
    result = manager.load_for_task(**dest)
    assert result.superseded_versions == 1 and retired_id in result.inactive_ids
    assert retired_id not in [c.lesson.id for c in result.selected_lessons]


def test_behavior_from_real_trace():
    sample = json.loads((REAL / "results/20261214/trace.sample.json").read_text(encoding="utf8"))
    calls = [e["tool"] + ("" if e["ok"] else "!") for e in sample if e["event"] == "tool_result"]
    behavioral = actions(calls)
    assert behavioral["failed_self_test"] and behavioral["test_calls"] >= 1
    assert behavioral["successful_edits"] >= 1 and not behavioral["last_self_test_green"]


def test_mcp_json_comparison_repeated_servers():
    work = ROOT / ".tmp_sandbox/work"
    work.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        with TemporaryDirectory(dir=work, prefix="agent-harness-") as tmp:
            repo = Path(tmp) / "repo"
            shutil.copytree(SMALL / "src", repo)
            with ready_mcp(repo, "agent-harness-sandbox:py311") as service:
                with httpx.Client(trust_env=False, timeout=10) as client:
                    url, auth = service["url"], service["headers"]
                    assert client.get(url).status_code == 403
                    assert client.get(url, headers=auth).status_code == 405
                    response = client.post(url, headers={**auth, "Accept": "application/json, text/event-stream"},
                                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                    assert response.status_code == 200
                    assert {t["name"] for t in response.json()["result"]["tools"]} == {
                        "list_files", "grep", "read_file", "edit_file", "run_pytest"}

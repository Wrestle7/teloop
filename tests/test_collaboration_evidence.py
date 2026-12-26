"""真实工具读取、编辑与 pytest 产生的材料，直接调用证据解析器和复核准入，无模型请求。"""
from __future__ import annotations

from contextlib import asynccontextmanager
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pytest

from agent_harness.closeout import CloseoutConfig, Requirement
from agent_harness.config import AgentConfig
from agent_harness.context.manager import with_advice
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.evidence import EvidenceBook
from agent_harness.loop.explorer import _complete_lines, exploration_tools, merge_branches
from agent_harness.loop.review import diff_material, prepare_review_request
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.budget import BudgetLedger
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.tools import AutoApprovePolicy, DenyHighRiskPolicy, create_builtin_registry
from agent_harness.trace import JsonlTraceWriter, read_trace


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "benchmarks/task_01_rate_limiter"
TASK = json.loads((REPO / "task.json").read_text(encoding="utf8"))["prompt"]
SOURCE = "src/limiter.py"
TEST = "tests/test_limiter.py"
QUOTA = TEST + "::test_enforces_exact_max_requests"


def _call(name, **arguments):
    return ToolCall(id=uuid4().hex, name=name, arguments_raw=json.dumps(arguments))


async def _read(book, path, first, last):
    registry = exploration_tools(create_builtin_registry(book.box))
    call = _call("read_file", path=path, start_line=first, end_line=last)
    result = await registry.execute(call, permission_policy=DenyHighRiskPolicy())
    return call, result


def _line(path, n):
    return (REPO / path).read_text(encoding="utf8").splitlines()[n-1].strip()


def _resolve(book, *references):
    # 输入直接取自操作者选定的已读源码。这里测试编号解析，不生成或回放模型回复。
    return book.resolve(json.dumps({"findings": [{"evidence": key, "reason": line} for key, line in references]}))


async def test_real_reads_namespaced_ids_visible_lines_and_expiry():
    with SandboxWorkspace(REPO) as box:
        a = EvidenceBook(box, node="explore_a")
        b = EvidenceBook(box, node="explore_b")
        call_a, result = await _read(a, SOURCE, 31, 37)
        assert result.ok
        cut = result.content.index("L35:") + 6
        delivered = _complete_lines(result.content, cut)
        aid, = a.observe(call_a, delivered)
        assert (a.items[aid].start, a.items[aid].end) == (31, 34)
        assert a.observe(call_a, delivered) == [aid]
        missing, error = await _read(a, SOURCE, 10000, 10001)
        assert not error.ok and not a.observe(missing, error.content)
        call_b, tests = await _read(b, TEST, 8, 14)
        bid, = b.observe(call_b, tests.content)
        other, result = await _read(b, TEST, 17, 21)
        second, = b.observe(other, result.content)
        assert aid == bid == "E1" and second == "E2"
        first = _resolve(a, (aid, _line(SOURCE, 34)), (aid, _line(SOURCE, 34)), (second, _line(TEST, 20)))
        last = _resolve(b, (bid, _line(TEST, 13)))
        assert first["accepted"] == 1 and first["rejected"] == 2
        assert not _resolve(a, (aid, b.items[second].location))["accepted"]
        results = {"explore_b": last, "explore_a": first}
        merged = merge_branches(results, box, 0)
        assert merged == merge_branches(dict(reversed(results.items())), box, 0)
        assert merged["accepted"] == 2 and merged["rejected"] == 2
        assert [(e["node"], e["id"], e["call_id"], e["path"]) for e in merged["evidence"]] == [
            ("explore_a", aid, call_a.id, SOURCE), ("explore_b", bid, call_b.id, TEST),
        ]
        assert merged["evidence"][0]["file_digest"] == sha256((REPO / SOURCE).read_bytes()).hexdigest()
        assert len(merged["summary"]) <= 1200 and TEST in merged["summary"] and SOURCE in merged["summary"]
        original = [{"role": "user", "content": TASK}]
        shown = with_advice(original, workspace=box, revision=0, exploration=merged)
        assert shown != original and original[0]["content"] == TASK
        assert with_advice(original, workspace=box, revision=1, exploration=merged) == original
        edit = _call("edit_file", path=SOURCE, old_text="> self.max_requests:", new_text=">= self.max_requests:")
        changed = await create_builtin_registry(box).execute(edit, permission_policy=AutoApprovePolicy())
        assert changed.ok
        assert with_advice(original, workspace=box, revision=0, exploration=merged) == original
        remaining = merge_branches(results, box, 0)
        assert remaining["accepted"] == 1 and remaining["evidence"][0]["node"] == "explore_b"
        assert not merge_branches(results, box, 1)["summary"]


async def test_same_public_boundary_retains_both_distinct_assertions():
    with SandboxWorkspace(REPO) as box:
        reports = {}
        books = {}
        for node, line in (("explore_a", 12), ("explore_b", 13)):
            book = EvidenceBook(box, node=node)
            call, output = await _read(book, TEST, 10, 13)
            key, = book.observe(call, output.content)
            reports[node] = _resolve(book, (key, _line(TEST, line)))
            books[node] = book
        different = merge_branches(reports, box, 0)
        assert not different["conflicts"] and "多条假设" in different["summary"]
        assert all(_line(TEST, n) in different["summary"] for n in (12, 13))
        both = _resolve(book, (key, _line(TEST, 12)), (key, _line(TEST, 13)))
        assert both["accepted"] == 1 and both["rejected"] == 0 and len(both["notes"][key]) == 2
        # 同一个第 4 次请求，实际实现返回 True，公开断言要求 False。
        verdict = await create_builtin_registry(box).execute(
            _call("run_pytest", target=QUOTA), permission_policy=AutoApprovePolicy(),
        )
        assert verdict.exit_code == 1 and "assert True is False" in verdict.content
        condition = _line(TEST, 13).removeprefix("assert ").partition(" is ")[0]
        for node, outcome in (("explore_a", True), ("explore_b", False)):
            reports[node] = books[node].resolve(json.dumps({"findings": [{
                "evidence": key, "reason": _line(TEST, 13), "condition": condition, "expected": outcome,
            }]}))
        result = merge_branches(reports, box, 0)
        assert result["conflicts"] == 1 and result["summary"].count(TEST) == 1
        assert all(ref["conflict"] for ref in result["evidence"])
        assert "预期为 True" in result["summary"] and "预期为 False" in result["summary"]


@asynccontextmanager
async def _session(tmp_path, *, mapped=False):
    items = (Requirement(id="quota", text=TASK, tests=(QUOTA,), instances=(QUOTA,)),) if mapped else ()
    cfg = AgentConfig(provider="siliconflow", input_token_upper_bound=32768, review_diff=True,
                      closeout=CloseoutConfig(coverage=mapped, requirements=items))
    spec = RunSpec.create(source="managed", repo=REPO, task=TASK, config=cfg, auto_approve_pytest=True)
    trace = JsonlTraceWriter(tmp_path, uuid4().hex)
    async with open_run(spec) as session:
        controller = CompletionController(cfg, TASK, session.sandbox, session.verifier, session.policy, trace)
        ledger = BudgetLedger(cfg, BudgetState())
        state = {}
        file = tmp_path / "progress.json"

        def save():
            file.write_text(json.dumps(state), encoding="utf8")

        async def prepare(step):
            return await prepare_review_request(task=TASK, workspace=session.sandbox, trace=trace,
                                                ledger=ledger, state=state, save=save, completion=controller,
                                                step=step)

        async def execute(step, name, **args):
            call = _call(name, **args)
            result = await session.registry.execute(call, permission_policy=session.policy, trace=trace, step=step)
            assert result.ok, result.content
            controller.observe(step, call, result)
            return result

        async def fix(step, attr):
            await execute(step, "edit_file", path=SOURCE, old_text=f"> self.{attr}:", new_text=f">= self.{attr}:")

        yield controller, prepare, execute, fix, state
        assert ledger.budget.physical_requests == 0


async def test_review_without_closeout_needs_a_test_after_last_edit(tmp_path):
    async with _session(tmp_path) as (c, prepare, execute, fix, state):
        assert not c.options.enabled and (await prepare(0))["reason"] == "no_edit"
        await fix(1, "max_requests")
        await execute(2, "run_pytest", target=QUOTA)
        await fix(2, "window_seconds")
        assert (await prepare(2))["reason"] == "no_successful_test" and not c.state.public_runs
        completed = await execute(3, "run_pytest")
        assert c.state.public is True and not c.state.public_runs
        assert await prepare(3) is None
        assert c.state.public_runs == 1 and c.state.final_public is None
        restored = json.loads((tmp_path / "progress.json").read_text(encoding="utf8"))
        assert restored == state
        body = restored["inputs"][1]["content"]
        assert ">= self.max_requests" in body and ">= self.window_seconds" in body
        assert TASK in body and completed.content not in body and "explore_a" not in body
        assert state["sources"] and {e["source"] for e in state["sources"].values()} == {"diff"}
        assert await prepare(3) is None and c.state.public_runs == 1
        events = read_trace(c.trace.path)
        assert [e.payload["purpose"] for e in events if e.event_type == "public_check"] == ["review"]


@pytest.mark.parametrize("denied", [True, False])
async def test_review_never_certifies_only_a_targeted_test(tmp_path, denied):
    async with _session(tmp_path) as (c, prepare, execute, fix, state):
        await fix(1, "max_requests")
        await execute(2, "run_pytest", target=QUOTA)
        if denied:
            c.policy = DenyHighRiskPolicy()
        result = await prepare(2)
        assert result["reason"] == ("permission_denied" if denied else "public_failed")
        assert bool(result["feedback"]) != denied
        assert await prepare(3) == result
        assert c.state.public_runs == int(not denied)
        assert "inputs" not in state and not result["evidence"] and c.state.accepted is not True


async def test_review_reuses_independent_verdict_and_checks_mapped_item(tmp_path):
    async with _session(tmp_path, mapped=True) as (c, prepare, execute, fix, state):
        await fix(1, "max_requests")
        await fix(1, "window_seconds")
        await execute(2, "run_pytest")
        independent = await c.verify_public(2, "proactive")
        assert independent.passed and not c.state.verified
        assert await prepare(2) is None
        assert c.state.verified == c.state.coverage_runs == c.state.public_runs == 1
        assert state["candidate_digest"] == independent.candidate_digest
        assert {e["source"] for e in state["sources"].values()} == {"diff", "public_check"}


async def test_large_real_diff_is_never_silently_clipped(tmp_path):
    async with _session(tmp_path) as (c, _, execute, _, _):
        code = (ROOT / "src/agent_harness/loop/completion.py").read_text(encoding="utf8")
        await execute(1, "edit_file", path=SOURCE, old_text=_line(SOURCE, 1), new_text=repr(code))
        candidate = freeze_candidate(c.box)
        assert len(candidate.changes[SOURCE][1]) > 8000
        book = EvidenceBook(c.box, node="review", revision=c.state.revision)
        assert not diff_material(candidate, book) and not book.items


async def test_review_material_retains_missing_newline_and_ordinary_empty_result(tmp_path):
    async with _session(tmp_path) as (c, _, execute, _, _):
        text = (REPO / SOURCE).read_text(encoding="utf8")
        assert text.endswith("\n")
        old = "".join(text.splitlines(keepends=True)[-2:])
        await execute(1, "edit_file", path=SOURCE, old_text=old, new_text=old.rstrip("\n"))
        book = EvidenceBook(c.box, node="review", revision=c.state.revision)
        data = diff_material(freeze_candidate(c.box), book)
        item, = book.items.values()
        assert item.end == len(text.splitlines()) and data.count("No newline at end of file") == 1
        assert book.valid(item.reference("E1"))
        unchanged = book.resolve('{"findings":[]}', review=True)
        assert unchanged["status"] == "completed" and unchanged["reason"] == "no_findings"
        assert not unchanged["summary"] and not unchanged["evidence"] and c.state.accepted is None
        assert book.resolve(data, review=True)["reason"] == "invalid_brief"

"""在正式题目上核对数据导出、作答权限和独立评分。"""
import json

import pytest

from agent_harness.loop.verifier import make_no_test_edit_guard
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import freeze_candidate, is_test_rel_path
from agent_harness.schemas import ToolCall
from agent_harness.tools import AutoApprovePolicy, create_builtin_registry
from scripts import general_bench as bench


@pytest.fixture(scope="module")
def cases():
    return {case.task.task_id: case for case in bench.dataset()}


def test_public_rows_match_isolated_workspaces(cases, tmp_path):
    target = tmp_path / "public.jsonl"
    bench.export(list(cases.values()), target)
    with pytest.raises(FileExistsError):
        bench.export(list(cases.values()), target)
    rows = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    assert [row["task_id"] for row in rows] == list(bench.IDS)
    for row in rows:
        case = cases[row["task_id"]]
        with SandboxWorkspace(case.task.repo_path, work_parent=tmp_path) as box:
            visible = {p.relative_to(box.root).as_posix(): p.read_text(encoding="utf-8")
                       for p in box.root.rglob("*") if p.is_file()}
        assert row["files"] == visible
        assert "repo_path" not in row and bench.HIDDEN not in visible
        if case.task.task_id.startswith("task_c"):
            serialized = json.dumps(row, ensure_ascii=False)
            for source in case.card.sources:
                assert str(source.url) not in serialized and "/pull/" not in serialized
                assert all(token not in serialized for token in source.version.split(" @ "))
        assert {k for k in visible if not is_test_rel_path(k)} == set(row["deliverables"])
        assert all((case.reference / name).read_text(encoding="utf-8") != visible[name]
                   for name in row["deliverables"])


async def exercise_tools(case, work):
    with SandboxWorkspace(case.task.repo_path, work_parent=work) as box:
        box.freeze_baseline()
        tools = create_builtin_registry(box)
        policy = AutoApprovePolicy(write_guard=make_no_test_edit_guard(box))

        async def call(name, **kwargs):
            action = ToolCall(id=name, name=name, arguments_raw=json.dumps(kwargs, ensure_ascii=False))
            return await tools.execute(action, permission_policy=policy)

        listing = await call("list_files")
        assert listing.ok and "hidden_tests" not in listing.content
        assert not (await call("read_file", path=bench.HIDDEN)).ok
        for rel in case.files:
            assert rel in listing.content.splitlines()
            observed = await call("read_file", path=rel)
            assert observed.ok, (case.task.task_id, rel, observed.content)
            original = (box.root / rel).read_text(encoding="utf-8")
            if rel in case.card.deliverables:
                final = (case.reference / rel).read_text(encoding="utf-8")
                result = await call("edit_file", path=rel, old_text=original, new_text=final)
                assert result.ok and (box.root / rel).read_text(encoding="utf-8") == final
            else:
                assert is_test_rel_path(rel)
                assert make_no_test_edit_guard(box)("edit_file", {"path": rel}) is not None
        candidate = freeze_candidate(box)
        assert set(candidate.changes) == set(case.card.deliverables)
        assert not candidate.test_changes


async def test_every_solution_fits_existing_tools(cases, tmp_path):
    for case in cases.values():
        await exercise_tools(case, tmp_path)


async def test_grade_uses_distinct_public_and_hidden_checks(cases, tmp_path):
    case = cases["task_g01"]
    base = await bench.evaluate(case, None, mode="local", work=tmp_path)
    assert base["public"] == "pytest_failed" and base["hidden"] == "hidden_tests_failed"
    reference = await bench.evaluate(case, case.reference, mode="local", work=tmp_path)
    assert reference["passed"]
    # 保留真实引文，只对调两段同样长的证据，检验公开结构与结论核查的差别。
    path = tmp_path / "submission"
    path.mkdir()
    result = json.loads((case.reference / "answer.json").read_bytes())
    first, second = (result["checks"][key] for key in ("A", "B"))
    first["cites"], second["cites"] = second["cites"], first["cites"]
    (path / "answer.json").write_text(json.dumps(result), encoding="utf-8")
    swapped = await bench.evaluate(case, path, mode="local", work=tmp_path)
    assert swapped["public"] == "pytest_passed"
    assert swapped["hidden"] == "hidden_tests_failed" and not swapped["passed"]


async def test_only_declared_files_are_accepted(cases, tmp_path):
    case = cases["task_g01"]
    with pytest.raises(ValueError, match="提交目录"):
        await bench.evaluate(case, case.task.repo_path / "acceptance", mode="local", work=tmp_path)
    with pytest.raises(ValueError, match="Docker"):
        await bench.evaluate(cases["task_c01"], cases["task_c02"].reference, mode="local", work=tmp_path)

def test_dev_is_separate_and_controls_are_bound_to_real_deliveries(cases):
    assert set(cases) == set(bench.IDS)
    assert sum(len(s.ids) for s in bench.SUITES.values()) == len(bench.BY_ID) == 54
    assert [len(s.coding) for s in bench.SUITES.values()] == [6, 2, 2]
    assert all(not s.root.is_relative_to(bench.ROOT) for s in bench.SUITES.values() if s.key != "dev")
    controls = bench.controls(list(cases.values()))
    assert len(controls) == 30
    assert sum(c.accept for rows in controls.values() for c in rows) == 8
    for name, rows in controls.items():
        assert sum(not row.accept for row in rows) == 1
        for row in rows:
            alternatives = row.files(cases[name])
            assert all(not is_test_rel_path(p) for p in alternatives)
            if cases[name].coding:
                assert set(alternatives) == {row.module}
                assert alternatives[row.module] == (cases[name].reference / row.module).read_bytes()


async def test_semantically_equal_and_incomplete_submissions(cases, tmp_path):
    subset = [cases[k] for k in ("task_g07", "task_g13", "task_c01")]
    await bench.contrast(subset, "local", tmp_path)


def test_general_only_is_complete_without_exposing_python(cases, tmp_path):
    path = tmp_path / "business.jsonl"
    selected = [case for case in cases.values() if not case.coding]
    bench.export(selected, path, plain=True)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 24
    for row in rows:
        case = cases[row["task_id"]]
        assert row["requirements"] == [req.text for req in case.task.requirements]
        assert set(row["files"]) == set(case.files) - {"task.json", bench.PUBLIC}
        assert set(row["deliverables"]) <= row["files"].keys()
        assert not any(p.endswith(".py") for p in row["files"])
    with pytest.raises(ValueError, match="非编程"):
        cases["task_c01"].record(plain=True)

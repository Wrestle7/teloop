"""从真实归档复算盲测，移除或交叉使用其中的记录，确认异常不能算通过。"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path, PurePosixPath

import pytest

from agent_harness.evals.runner import BenchmarkTask
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import freeze_candidate, tree_hashes
from agent_harness.sandbox.patch import manifest_digest
from scripts.blind_checks import HIDDEN, PUBLIC, REGRESSION, TARGET, check_nodes, read_outcomes, run_checks
from scripts.blind_git import ROOT, check_names, check_path, open_cache
from scripts.blind_suite import (
    CASES, NUMBERS, TASKS, assemble, checks, frozen_report, read_case, summary, verify_record, verify_report,
)


def test_frozen_cases_have_independent_sources_and_red_green_evidence():
    report = frozen_report()
    cases = [read_case(n) for n in NUMBERS]
    counts = summary(cases)
    assert counts["single"] == counts["cross"] == 12
    assert counts["three_plus"] >= 6
    assert len(counts["repositories"]) >= 4
    assert counts["requirements"] >= 48
    for case in cases:
        item = report["tasks"][case["id"]]
        base, fix = item["original"], item["reference"]
        assert base["candidate_digest"] != fix["candidate_digest"]
        assert base["baseline_digest"] == fix["baseline_digest"]
        assert base["tests_digest"] == fix["tests_digest"]
        assert base["checks"]["public"] == {REGRESSION: "passed", TARGET: "assertion"}
        assert "failed" in base["requirements"].values()
        assert set(base["checks"]["hidden"].values()) == {"passed", "assertion"}
        assert all(set(results.values()) == {"passed"} for results in fix["checks"].values())
        assert item["implementation_files"] == len(item["changed"]) == len(case["changed"])


def test_only_public_material_reaches_task_and_every_requirement_is_bound():
    report = frozen_report()
    for number in NUMBERS:
        case = read_case(number)
        files, nodes = checks(case)
        item = report["tasks"][case["id"]]
        meta = json.loads(files["task.json"])
        task = BenchmarkTask.model_validate({**meta, "repo_path": CASES / number})
        assert (task.bug_type, task.difficulty) == ("maintenance", "medium")
        assert task.prompt == case["prompt"]
        assert {n for r in task.requirements for n in r.instances} == set(nodes["requirements"])
        assert not (set(meta) & {"repo", "upstream", "base", "fix", "kind", "include", "changed"})
        visible = item["production"] | {n: h for n, h in item["checks"].items() if n != HIDDEN}
        assert manifest_digest(visible) == item["original"]["baseline_digest"]
        assert item["checks"][HIDDEN] not in visible.values()
        with pytest.raises(ValueError, match="必验项"):
            check_nodes(files, case["requirements"][:-1])


def test_refuse_missing_case_duplicate_source_or_swapped_reference():
    report = frozen_report()
    report["tasks"].pop(TASKS[-1])
    with pytest.raises(ValueError, match="题号"):
        verify_report(report)
    first = read_case(NUMBERS[0])
    with pytest.raises(ValueError, match="复用"):
        summary([first, first])
    record = report["tasks"][TASKS[0]]
    record["reference"] = report["tasks"][TASKS[1]]["reference"]
    with pytest.raises(ValueError):
        verify_record(first, record)


def test_green_reference_cannot_be_reused_for_parent_or_hide_missing_instance():
    case = read_case(NUMBERS[0])
    original = frozen_report()["tasks"][case["id"]]
    for scope in ("public", "requirements", "hidden"):
        record = deepcopy(original)
        record["original"]["checks"][scope] = record["reference"]["checks"][scope]
        with pytest.raises(ValueError):
            verify_record(case, record)
        record = deepcopy(original)
        record["reference"]["checks"][scope].popitem()
        with pytest.raises(ValueError, match="实例不全"):
            verify_record(case, record)


def test_a_self_consistent_combination_is_not_the_audited_release():
    report = frozen_report()
    case = read_case(NUMBERS[0])
    item = report["tasks"][case["id"]]
    # 在独立副本上换入同一题参考版关于排版的真实回执，另一项排序检查仍为失败。
    original, reference = item["original"], item["reference"]
    requirement = next(r for r in case["requirements"] if r["id"] == "layout")
    node, = requirement["tests"]
    original["checks"]["requirements"][node] = reference["checks"]["requirements"][node]
    original["requirements"]["layout"] = reference["requirements"]["layout"]
    verify_record(case, item)
    with pytest.raises(ValueError, match="冻结摘要"):
        verify_report(report)


def test_source_and_test_digests_are_checked_individually():
    report = frozen_report()
    first = read_case(NUMBERS[0])
    item = report["tasks"][first["id"]]
    for field in ("production", "changed", "checks"):
        record = deepcopy(item)
        record[field].popitem()
        with pytest.raises(ValueError):
            verify_record(first, record)
    record = deepcopy(item)
    record["checks"][PUBLIC] = report["tasks"][TASKS[1]]["checks"][PUBLIC]
    with pytest.raises(ValueError):
        verify_record(first, record)


def test_export_rejects_absolute_parent_protected_and_colliding_paths(tmp_path):
    case = read_case(NUMBERS[0])
    name = case["changed"][0]
    check_path(name)
    for path in (str(CASES), str(Path("..") / name), HIDDEN, PUBLIC, "task.json", "pytest.ini"):
        with pytest.raises(ValueError):
            check_path(path)
    with pytest.raises(ValueError, match="大小写冲突"):
        check_names([name, name.upper()])
    files, _ = checks(case)
    with pytest.raises(ValueError):
        assemble(tmp_path / case["id"], files | {"../" + PUBLIC: files[PUBLIC]})
    with pytest.raises(ValueError, match="缺少"):
        open_cache(case["upstream"], directory=tmp_path)
    assert not list(tmp_path.iterdir())


def test_export_rejects_windows_device_names_on_every_host():
    source = PurePosixPath(read_case(NUMBERS[0])["changed"][0])
    check_path(source.as_posix())
    for device in ("NUL", "cOn", "COM1", "LPT²"):
        for path in (source.with_stem(device), source.parent / device / source.name):
            with pytest.raises(ValueError, match="拒绝保留路径"):
                check_path(path.as_posix())
    for suffix in (" ", "."):
        with pytest.raises(ValueError, match="拒绝保留路径"):
            check_path(source.as_posix() + suffix)


@pytest.mark.asyncio
async def test_junit_rejects_partial_collection_on_real_limiter():
    names = ["test_enforces_exact_max_requests", "test_exact_window_boundary_expires_old_event",
             "test_snapshot_reflects_usage_after_expiry", "test_users_are_isolated"]
    nodes = ["tests/test_limiter.py::" + name for name in names]
    with SandboxWorkspace(ROOT / "benchmarks/task_01_rate_limiter") as box:
        args = ["-q", "--tb=short", "-o", "junit_family=legacy", "--junitxml=report.xml"]
        result = await box.run_pytest([*args, "tests"], timeout_sec=30)
        assert result.exit_code == 1
        report = box.root / "report.xml"
        assert read_outcomes(report, nodes, result.exit_code) == dict.fromkeys(nodes, "assertion")
        partial = await box.run_pytest([*args, *nodes[:-1]], timeout_sec=30)
        assert partial.exit_code == 1
        with pytest.raises(ValueError, match="JUnit"):
            read_outcomes(report, nodes, partial.exit_code)


@pytest.mark.asyncio
async def test_independent_check_never_executes_a_local_candidate(tmp_path):
    # 只装配真实测试材料。检查终审目录未复制，执行模式不符时应在启动子进程前拒绝。
    case = read_case(NUMBERS[0])
    files, expected = checks(case)
    folder = tmp_path / case["id"]
    assemble(folder, files)
    hidden = folder / "hidden_tests"
    with SandboxWorkspace(folder, mode="local") as box:
        assert not (box.root / "hidden_tests").exists()
        candidate = freeze_candidate(box)
        with pytest.raises(ValueError, match="固定 Docker 镜像"):
            await run_checks(candidate, expected, hidden_root=hidden,
                             hidden_digest=manifest_digest(tree_hashes(hidden)))

"""真实 JUnit 的缺项、交叉使用和两种有相反检测结果的上游修复子集。"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import shutil

import pytest

from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import tree_hashes
from agent_harness.sandbox.patch import export_patch, manifest_digest
from scripts import blind_suite
from scripts.blind_git import CACHE, open_cache, source_files
from scripts.frozen_replay import digest, junit_results
from scripts.frozen_score import replay_patch
from scripts.real_suite import ROOT


@pytest.mark.asyncio
async def test_real_junit_needs_every_instance_and_the_matching_execution(tmp_path):
    root = ROOT / "benchmarks/task_01_rate_limiter"
    name = "tests/test_limiter.py"
    source = (root / name).read_bytes()
    instances = sorted(f"{name}::{node.name}" for node in ast.parse(source).body
                       if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"))
    prefix = digest(source)
    other = digest((root / "task.json").read_bytes())
    with SandboxWorkspace(root, work_parent=tmp_path) as box:
        args = ["-q", "--tb=short", "-o", "junit_family=legacy",
                "--junit-prefix=" + prefix, "--junitxml=cases.xml"]
        full = await box.run_pytest([*args, name], timeout_sec=30)
        data = (box.root / "cases.xml").read_bytes()
        assert full.exit_code == 1
        assert junit_results(data, instances, full.exit_code, prefix) == dict.fromkeys(instances, "assertion")
        assert set(junit_results(data, instances, full.exit_code, other).values()) == {"report_mismatch"}
        assert set(junit_results(data[:-20], instances, full.exit_code, prefix).values()) == {"invalid_report"}
        partial = await box.run_pytest([*args, *instances[:-1]], timeout_sec=30)
        reduced = (box.root / "cases.xml").read_bytes()
        assert partial.exit_code == 1
        assert set(junit_results(reduced, instances, partial.exit_code, prefix).values()) == {"missing_instance"}
        assert set(junit_results(data, instances[:-1], full.exit_code, prefix).values()) == {"unexpected_instance"}


def test_docker_actual_marshmallow_subsets_disagree_and_cannot_exchange_manifests(tmp_path):
    if not os.environ.get("TELOOP_BLIND_SUITE"):
        pytest.skip("需用 TELOOP_BLIND_SUITE 指向完整的盲测装配目录")
    case = blind_suite.read_case("07")
    cache = Path(os.environ.get("TELOOP_BLIND_CACHE", CACHE)).absolute()
    if not (cache / (case["repo"] + ".git")).is_dir():
        pytest.skip("需用 TELOOP_BLIND_CACHE 指向已核验来源的本地 Git 缓存")
    tasks = blind_suite.load_tasks(Path(os.environ["TELOOP_BLIND_SUITE"]).absolute())
    task = tasks[case["id"]]
    parent, fixed = source_files(case, open_cache(case["upstream"], directory=cache))
    original = tree_hashes(task.repo_path, hidden=True)
    base = manifest_digest(tree_hashes(task.repo_path, source=True))
    patches = {}
    for name in ("schema", "fields"):
        changes = {path: (parent[path], content) for path, content in fixed.items()
                   if Path(path).stem in {name, "utils"}}
        assert len(changes) == 2
        path = tmp_path / name / "changes.patch"
        assert export_patch(changes, path, baseline_digest=base) == path
        patches[name] = path
        record = replay_patch(task, path)
        assert record["kind"] == "validation_only" and record["applied"] and not record["eligible"]
        assert record["regression"] == "passed" and record["public"] == record["hidden"] == (
            "passed" if name == "schema" else "assertion")
        assert set(record["requirements"].values()) == ({"failed"} if name == "schema" else {"verified"})
        assert tree_hashes(task.repo_path, hidden=True) == original
    with pytest.raises(ValueError, match="基线"):
        replay_patch(tasks["task_blind_06"], patches["fields"])
    with pytest.raises(ValueError, match="固定"):
        replay_patch(task, patches["schema"], image=case["repo"])
    shutil.copyfile(patches["schema"].with_suffix(".patch.json"), patches["fields"].with_suffix(".patch.json"))
    with pytest.raises(ValueError, match="清单"):
        replay_patch(task, patches["fields"])
    assert original == tree_hashes(task.repo_path, hidden=True)

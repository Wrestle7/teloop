"""从同一宿主项目内并发运行真实测试收集，检查配置、插件和环境变量的边界。"""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

from agent_harness.evals.runner import run_hidden_tests_holdout
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.schemas import ToolCall
from agent_harness.tools import AutoApprovePolicy, create_builtin_registry


ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT / "benchmarks/task_01_rate_limiter"
PROBE = Path(__file__).with_name("_pytest_scope_probe.py")
TARGET = "tests/test_limiter.py::test_users_are_isolated"


async def test_nested_parallel_collection_stays_inside_each_repo(tmp_path):
    shutil.copy2(ROOT / "pyproject.toml", tmp_path)
    shutil.copy2(PROBE, tmp_path / "conftest.py")
    with ExitStack() as stack:
        boxes = [stack.enter_context(SandboxWorkspace(REPO, work_parent=tmp_path)) for _ in range(4)]
        for box in boxes:
            shutil.copy2(PROBE, box.root / "conftest.py")
        shutil.copy2(ROOT / "pyproject.toml", boxes[1].root)
        shutil.copy2(ROOT / "benchmarks_real/pytest.ini", boxes[2].root)
        shutil.copy2(ROOT / "pyproject.toml", boxes[3].root)
        shutil.copy2(ROOT / "benchmarks_real/pytest.ini", boxes[3].root)
        tasks = [box.run_pytest(["--collect-only", "-q", *([TARGET] if i >= 2 else [])], timeout_sec=45)
                 for i, box in enumerate(boxes)]
        results = await asyncio.gather(*tasks)
        assert [r.exit_code for r in results] == [0] * 4
        reports = [json.loads((box.root / "inner.json").read_text(encoding="utf8")) for box in boxes]
        print("roots", [r["own_root"] for r in reports], "configs", [r["config"] for r in reports],
              "counts", [len(r["nodes"]) for r in reports])
        assert all(r["own_root"] for r in reports)
        assert not any(r["host_flags"] for r in reports)
        assert not any((box.root / "outer.json").exists() for box in boxes)
        assert [r["config"] for r in reports] == [None, "pyproject.toml", "pytest.ini", "pytest.ini"]
        assert [r["testpaths"] for r in reports] == [[], ["tests"], ["acceptance"], ["acceptance"]]
        assert len(reports[0]["nodes"]) == 4 and reports[0]["nodes"] == reports[1]["nodes"]
        assert reports[2]["nodes"] == reports[3]["nodes"] == [TARGET]


def test_real_host_options_cannot_filter_the_requested_test(tmp_path):
    with SandboxWorkspace(REPO, work_parent=tmp_path) as box:
        shutil.copy2(PROBE, box.root / "conftest.py")
        env = dict(os.environ, PYTEST_ADDOPTS="-k snapshot", PYTHONPATH=str(ROOT / "src"))
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(box.root)], cwd=tmp_path,
                              env=env, timeout=60, capture_output=True)
        assert proc.returncode == 0
        report = json.loads((box.root / "inner.json").read_text(encoding="utf8"))
        assert report["nodes"] == [TARGET] and not report["host_flags"]


async def test_legacy_hidden_entry_uses_the_same_repo_boundary(tmp_path):
    shutil.copy2(ROOT / "pyproject.toml", tmp_path)
    shutil.copy2(PROBE, tmp_path / "conftest.py")
    with SandboxWorkspace(REPO, work_parent=tmp_path) as box:
        shutil.copy2(PROBE, box.root / "conftest.py")
        assert await run_hidden_tests_holdout(REPO, box.root) == (False, "hidden_tests_failed")
        registry = create_builtin_registry(box)
        for name in ("max_requests", "window_seconds"):
            args = {"path": "src/limiter.py", "old_text": f"> self.{name}:", "new_text": f">= self.{name}:"}
            call = ToolCall(id=uuid4().hex, name="edit_file", arguments_raw=json.dumps(args))
            result = await registry.execute(call, permission_policy=AutoApprovePolicy())
            assert result.ok
        assert await run_hidden_tests_holdout(REPO, box.root) == (True, "public_and_hidden_passed")
        report = json.loads((box.root / "inner.json").read_text(encoding="utf8"))
        assert report["own_root"] and not report["host_flags"] and not (box.root / "outer.json").exists()
        assert report["nodes"] and all(node.startswith("hidden_tests/") for node in report["nodes"])


if __name__ == "__main__":
    workspace = SandboxWorkspace.from_existing_dir(Path(sys.argv[1]))
    command = workspace.run_pytest(["--collect-only", "-q", TARGET], timeout_sec=45)
    raise SystemExit(asyncio.run(command).exit_code)

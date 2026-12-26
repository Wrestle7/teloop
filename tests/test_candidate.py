"""真实限流器题、pytest、Git 与可选 Docker 上的候选版本对照。"""
import json
from pathlib import Path
import shutil
import subprocess
from time import perf_counter

import pytest
from defusedxml import ElementTree

from agent_harness.cli import build_cli_spec
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import load_benchmark_tasks, run_hidden_tests_holdout
from agent_harness.runtime import open_run
from agent_harness.sandbox import PathViolationError, SandboxWorkspace, check_docker_available
from agent_harness.sandbox.candidate import CandidateDrift, freeze_candidate, tree_hashes
from agent_harness.sandbox.patch import checked_path, export_patch, inspect_patch, manifest_digest
from agent_harness.schemas import ToolCall


ROOT = Path(__file__).resolve().parents[1]
TASK = next(t for t in load_benchmark_tasks(ROOT / "benchmarks") if t.task_id == "task_01_rate_limiter")
SOURCE = "src/limiter.py"
TESTS = "tests/test_limiter.py"


def spec(repo=TASK.repo_path, *, development=False, mode="local"):
    if mode == "docker" and not check_docker_available().ready:
        pytest.skip("需 Docker 测试镜像")
    return build_cli_spec(AgentConfig(sandbox_mode=mode), repo, TASK.prompt, auto_approve_pytest=True,
                          development=development)


async def tool(session, name, **params):
    result = await session.registry.execute(
        ToolCall(id=name, name=name, arguments_raw=json.dumps(params)), permission_policy=session.policy,
    )
    assert result.ok, result.content


async def fix_quota(session):
    await tool(session, "edit_file", path=SOURCE, old_text="len(bucket) > self.max_requests",
               new_text="len(bucket) >= self.max_requests")


async def fix_window(session):
    await tool(session, "edit_file", path=SOURCE, old_text="bucket[0]) > self.window_seconds",
               new_text="bucket[0]) >= self.window_seconds")


@pytest.mark.parametrize("mode", ["local", "docker"])
async def test_writable_pytest_and_rebuilt_candidate_detect_real_junit_write(mode):
    async with open_run(spec(mode=mode)) as session:
        await fix_quota(session)
        await fix_window(session)
        box = session.sandbox
        candidate = freeze_candidate(box)
        verified = await session.verifier.verify()
        assert verified.passed and verified.candidate_digest == candidate.digest, verified.output
        assert verified.attempts == 1
        args = ["-q", f"--junitxml={SOURCE}"]
        # pytest 在全部用例通过后将真实 JUnit 报告写入实现所在位置。
        started = perf_counter()
        with pytest.raises(CandidateDrift) as drift:
            with candidate.workspace() as clean:
                prepared = perf_counter()
                result = await clean.run_pytest(args, timeout_sec=30)
                finished = perf_counter()
                assert result.exit_code == 0
        closed = perf_counter()
        assert drift.value.files == [SOURCE]
        assert freeze_candidate(box).digest == candidate.digest
        start_direct = perf_counter()
        direct = await box.run_pytest(args, timeout_sec=30)
        end_direct = perf_counter()
        print(f"{mode} direct_ms={(end_direct - start_direct) * 1000:.2f} "
              f"rebuilt_ms={(closed - started) * 1000:.2f} "
              f"prepare_and_check_ms={(prepared - started + closed - finished) * 1000:.2f}")
        assert direct.exit_code == 0
        assert (box.root / SOURCE).read_bytes() != candidate.changes[SOURCE][1]
        rejected = await session.verifier.verify()
        assert rejected.reason == "candidate_drift" and rejected.attempts == 0
        assert rejected.tampered_files == [SOURCE]


async def test_verifier_rejects_side_effect_with_passing_tests():
    # 故障配置属于本次独立测试仓库，宿主进程的 pytest 环境选项不会传入沙盒。
    with SandboxWorkspace(TASK.repo_path) as source:
        before = (source.root / SOURCE).read_bytes()
        (source.root / "pytest.ini").write_text(f"[pytest]\naddopts = --junitxml={SOURCE}\n", encoding="utf8")
        async with open_run(spec(source.root)) as session:
            await fix_quota(session)
            await fix_window(session)
            candidate = freeze_candidate(session.sandbox)
            with pytest.raises(CandidateDrift) as drift:
                with candidate.workspace() as copy:
                    written = await copy.run_pytest(["-q"], timeout_sec=30)
                    assert written.exit_code == 0
                    report = ElementTree.parse(copy.root / SOURCE)
                    assert len(report.findall(".//testcase")) == 4
            assert drift.value.files == [SOURCE]
            result = await session.verifier.verify()
            assert result.attempts == 1 and not result.passed
            assert result.reason == "candidate_drift" and result.tampered_files == [SOURCE]
            assert freeze_candidate(session.sandbox).digest == candidate.digest
            assert (source.root / SOURCE).read_bytes() == before

    # 使用没有故障配置的原题重新冻结基线，验证完全相同的修复字节可以正常通过。
    async with open_run(spec()) as session:
        await fix_quota(session)
        await fix_window(session)
        assert freeze_candidate(session.sandbox).changes == candidate.changes
        assert (await session.verifier.verify()).passed


async def test_registered_bytes_replay_and_external_drift(tmp_path):
    with SandboxWorkspace(TASK.repo_path) as source:
        async with open_run(spec(source.root)) as session:
            await fix_quota(session)
            await fix_window(session)
            frozen = freeze_candidate(session.sandbox)
            # 在原仓新增文件，确认后到的修改不会混入本次导出。
            shutil.copy2(TASK.repo_path / "task.json", source.root / "src/task.json")
            checked = await session.verifier.verify()
            assert checked.passed and checked.candidate_digest == frozen.digest
            patch = export_patch(dict(frozen.changes), tmp_path / "limiter.patch",
                                 baseline_digest=frozen.baseline_digest)
            manifest = json.loads(Path(str(patch) + ".json").read_text(encoding="utf8"))
            assert manifest["candidate_digest"] == checked.candidate_digest
            assert manifest["changes_digest"] == checked.changes_digest
            with pytest.raises(ValueError, match="基线"):
                inspect_patch(source.root, patch, expected_candidate_digest=frozen.digest)
            assert inspect_patch(source.root, patch) == [SOURCE]
            with SandboxWorkspace(TASK.repo_path) as pristine:
                assert inspect_patch(pristine.root, patch, write=True,
                                     expected_candidate_digest=frozen.digest) == [SOURCE]
                assert (pristine.root / SOURCE).read_bytes() == frozen.changes[SOURCE][1]
                assert (await pristine.run_pytest(["-q"], timeout_sec=30)).exit_code == 0
            holdout = TASK.repo_path / "hidden_tests"
            digest = manifest_digest(tree_hashes(holdout, source=True))
            passed, reason = await run_hidden_tests_holdout(
                TASK.repo_path, session.sandbox.root, candidate=frozen, hidden_digest=digest,
            )
            assert passed and reason == "public_and_hidden_passed"
            assert not (session.sandbox.root / "hidden_tests").exists()
            shutil.copytree(holdout, source.root / "hidden_tests")
            shutil.copy2(TASK.repo_path / TESTS, source.root / "hidden_tests/test_limiter.py")
            passed, reason = await run_hidden_tests_holdout(
                source.root, session.sandbox.root, candidate=frozen, hidden_digest=digest,
            )
            assert not passed and reason == "hidden_tests_drift"


async def test_development_separates_preexisting_and_agent_tests():
    with SandboxWorkspace(TASK.repo_path) as source:
        subprocess.run(["git", "init", "-q"], cwd=source.root, check=True)
        subprocess.run(["git", "-c", "core.autocrlf=false", "add", TESTS], cwd=source.root, check=True)
        async with open_run(spec(source.root, development=True)) as session:
            await fix_quota(session)
            original = (source.root / TESTS).read_text(encoding="utf8")
            quota_only = original[:original.index("def test_exact_window")]
            await tool(session, "edit_file", path=TESTS, old_text=original, new_text=quota_only)
            added = "tests/test_quota.py"
            await tool(session, "create_file", path=added, content=quota_only)
            result = await session.verifier.verify()
            assert result.user_checks == ("task.json", TESTS)  # 未跟踪的任务约定和已暂存的测试都受保护
            assert result.agent_added_checks == (added,) and result.agent_changed_checks == (TESTS,)
            assert result.agent_tests_reason == "pytest_passed"
            assert result.original_reason == "pytest_failed" and not result.passed
            assert result.attempts == 2


async def test_public_dependency_needs_same_failure_on_unmodified_baseline(tmp_path):
    repo = tmp_path / TASK.task_id
    shutil.copytree(TASK.repo_path, repo, ignore=shutil.ignore_patterns("models.py"))
    async with open_run(spec(repo)) as session:
        await fix_quota(session)
        result = await session.verifier.verify()
        assert not result.passed and result.reason == "pytest_environment", result.output
        assert result.attempts == 2 and result.baseline_checked


def test_private_roots_excluded_without_losing_nested_business_directories():
    with SandboxWorkspace(TASK.repo_path) as source:
        private = ("runs", "traces", ".agent_harness", ".private", ".tmp_sandbox", "src/.private", "hidden_tests")
        nested = ("src/runs", "src/traces", "src/.agent_harness")
        for name in (*private, *nested):
            (source.root / name).mkdir()
            shutil.copy2(TASK.repo_path / "task.json", source.root / name / "task.json")
        with SandboxWorkspace(source.root) as box:
            box.freeze_baseline()
            candidate = freeze_candidate(box)
            assert dict(candidate.base.files) == tree_hashes(source.root, source=True)
            for name in private:
                assert not (box.root / name).exists()
                with pytest.raises(ValueError):
                    checked_path(box.root, name + "/task.json")
                with pytest.raises(PathViolationError):
                    box.resolve_path(name)
            for name in nested:
                rel = name + "/task.json"
                assert rel in candidate.base.files
                assert box.resolve_path(rel, must_exist=True) == checked_path(box.root, rel)

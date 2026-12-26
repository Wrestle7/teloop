"""在真实公开题和 pytest 子进程上检查验收范围、授权与证据复用。"""
import json
import shutil
from pathlib import Path

import pytest

from agent_harness.closeout import CloseoutConfig, CloseoutState, Requirement
from agent_harness.config import AgentConfig
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.coverage import node_results, report_instances, verify_requirements
from agent_harness.loop.verifier import PytestCompletionVerifier
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.tools import AutoApprovePolicy
from agent_harness.tools.permissions import DenyHighRiskPolicy
from agent_harness.trace import JsonlTraceWriter, read_trace

from .test_closeout import controller, fix_expiry, fix_quota


ROOT = Path(__file__).resolve().parents[1]
LIMITER = ROOT / "benchmarks/task_01_rate_limiter"
PARSER = ROOT / "benchmarks/task_02_ini_parser"
PUBLIC = ROOT / "benchmarks_real/closeout/19"
NODE = "test_requirements.py::test_invalid"
INSTANCES = (f"{NODE}[word]", f"{NODE}[dots]")


async def test_complete_partial_extra_and_duplicate_real_junit():
    with SandboxWorkspace(PUBLIC) as box:
        async def collect(name, *args):
            result = await box.run_pytest(
                ["-q", "--rootdir=.", "-o", "junit_family=legacy", f"--junitxml={name}.xml", *args],
                timeout_sec=20,
            )
            assert result.exit_code == 0, result.stdout + result.stderr
            return box.root / f"{name}.xml"

        complete = await collect("complete", NODE)
        partial = await collect("partial", INSTANCES[0])
        duplicate = await collect(
            "duplicate", "--keep-duplicates", "test_requirements.py", "test_requirements.py", "-k", "test_invalid",
        )
        assert report_instances(complete, {NODE}) == dict.fromkeys(INSTANCES, "passed")
        assert node_results(complete, {NODE}, {NODE: INSTANCES})[NODE] == "passed"
        assert node_results(partial, {NODE}, {NODE: INSTANCES})[NODE] == "missing_instance"
        assert node_results(complete, {NODE}, {NODE: INSTANCES[:1]})[NODE] == "unexpected_instance"
        assert node_results(duplicate, {NODE}, {NODE: INSTANCES})[NODE] == "duplicate_instance"
        with pytest.raises(ValueError, match="重复"):
            report_instances(duplicate, {NODE})


async def test_unfrozen_parameters_record_observations_without_claiming_full_coverage():
    policy = AutoApprovePolicy()
    item = Requirement(id="invalid", text="非法版本的校验", tests=(NODE,))
    with SandboxWorkspace(PUBLIC) as box:
        box.freeze_baseline()
        limited, ran = await verify_requirements(box, (item,), 0, 1, policy, 20)
        evidence = limited[item.id]
        assert ran and evidence.status == "unverified" and evidence.reason == "observed_only"
        assert dict(evidence.checks[0].observed) == dict.fromkeys(INSTANCES, "passed")
        frozen = Requirement(**item.model_dump(), instances=INSTANCES)
        final, ran = await verify_requirements(box, (frozen,), 0, 2, policy, 20, previous=limited)
        assert ran and final[item.id].status == "verified"
        assert evidence.mapping_digest != final[item.id].mapping_digest
        assert evidence.candidate_digest == final[item.id].candidate_digest == freeze_candidate(box).digest


async def test_real_collection_error_does_not_erase_independent_assertion_or_pass(tmp_path):
    # 把原始 INI 解析题的公开测试放在限流题副本内，无 src.errors 的环境可在基线上复核。
    repo = shutil.copytree(LIMITER, tmp_path / "repo")
    shutil.copy2(PARSER / "tests/test_parser.py", repo / "tests")
    shutil.copy2(PUBLIC / "test_requirements.py", repo)
    items = (
        Requirement(id="invalid", text="非法版本的校验", tests=(NODE,), instances=INSTANCES),
        Requirement(id="quota", text="不得超额", tests=("tests/test_limiter.py::test_enforces_exact_max_requests",)),
        Requirement(id="ini", text="解析分节", tests=("tests/test_parser.py::test_basic_sections_and_comments",)),
        Requirement(id="empty", text="空输入", tests=("requirements_public/test_requirements.py::test_empty",)),
        Requirement(id="manual", text="人工复核复杂度"),
    )
    with SandboxWorkspace(repo) as box:
        box.freeze_baseline()
        candidate = freeze_candidate(box)
        evidence, ran = await verify_requirements(box, items, 0, 1, AutoApprovePolicy(), 120)
        assert ran and evidence["invalid"].status == "verified"
        assert evidence["quota"].status == "failed" and evidence["quota"].reason == "assertion"
        assert evidence["ini"].status == "unverified" and evidence["ini"].reason == "pytest_environment"
        check = evidence["ini"].checks[0]
        assert check.attempts == 2 and check.baseline_checked
        assert evidence["empty"].reason == "missing_file" and evidence["empty"].checks[0].attempts == 0
        assert evidence["manual"].reason == "manual"
        for ev in evidence.values():
            assert ev.checked_at and ev.mapping_digest and ev.candidate_digest == candidate.digest
            assert ev.baseline_digest == candidate.baseline_digest and ev.changes_digest == candidate.changes_digest
            assert ev.tests_digest == candidate.tests_digest and ev.environment_digest == candidate.environment_digest
        reused, ran = await verify_requirements(box, items, 0, 2, DenyHighRiskPolicy(), 30, previous=evidence)
        assert not ran and reused == evidence
        state = CloseoutState(evidence=evidence, candidate_digest=candidate.digest)
        assert state.verified == 1 and state.gaps == ["quota", "ini", "empty"]
        state.invalidate(3)
        assert state.verified == 0 and not state.evidence and state.candidate_digest is None
        denied, ran = await verify_requirements(box, items, 1, 4, DenyHighRiskPolicy(), 30, previous=evidence)
        assert not ran and denied["invalid"].reason == "permission_denied"
        reused, ran = await verify_requirements(box, items, 1, 5, AutoApprovePolicy(), 30, previous=denied)
        assert not ran and reused == denied


async def test_no_coverage_formal_submission_and_limit_respect_denial(tmp_path):
    with SandboxWorkspace(LIMITER) as box:
        box.freeze_baseline()
        trace = JsonlTraceWriter(tmp_path, "denied")
        closeout = CompletionController(
            AgentConfig(), "修复窗口限流", box, PytestCompletionVerifier(box), DenyHighRiskPolicy(), trace,
        )
        verdict = await closeout.submit(1)
        assert not verdict.passed and verdict.reason == "permission_denied"
        await closeout.check_at_limit(2)
        assert closeout.state.final_public is None and closeout.state.public_runs == 0
        assert closeout.state.final_reason == "permission_denied" and closeout.state.public_denied
        assert closeout.state.accepted is False and closeout.state.acceptance_reason == "permission_denied"
        assert all(event.event_type != "public_check" for event in read_trace(trace.path))


async def test_independent_default_pass_does_not_override_a_declined_requirement(tmp_path):
    with SandboxWorkspace(LIMITER) as box:
        box.freeze_baseline()
        closeout = controller(box, tmp_path)
        await fix_quota(closeout)
        await fix_expiry(closeout)
        approved = closeout.policy
        closeout.policy = DenyHighRiskPolicy()
        await closeout.cover(4)
        closeout.policy = approved
        verdict = await closeout.submit(5)
        state = closeout.state
        assert state.public_runs == 1 and state.coverage_runs == 0
        assert state.final_public is True and not verdict.passed and state.accepted is False
        assert state.acceptance_reason == verdict.reason == "permission_denied"
        assert state.gaps == ["quota", "expiry"] and state.evidence["manual"].reason == "manual"
        assert state.candidate_digest == freeze_candidate(box).digest == verdict.candidate_digest


async def test_limit_check_is_not_a_submission_and_manual_review_is_disclosed(tmp_path):
    with SandboxWorkspace(LIMITER) as box:
        box.freeze_baseline()
        closeout = controller(box, tmp_path)
        await fix_quota(closeout)
        await fix_expiry(closeout)
        await closeout.check_at_limit(4)
        state = closeout.state
        assert state.final_public and state.accepted is None
        assert state.acceptance_reason == "verified_without_submission" and state.verified == 2
        assert (await closeout.submit(5)).passed and state.accepted is True
        assert state.public_runs == 2 and state.coverage_runs == 1
        assert state.evidence["manual"].status == "unverified" and "需人工核对" in closeout.board()
        state.invalidate(6)
        assert state.accepted is None and state.acceptance_reason is None and state.candidate_digest is None


def test_legacy_serialization_and_conflicting_explicit_instances():
    original = json.loads((ROOT / "benchmarks_real/closeout/02/requirements.json").read_text(encoding="utf-8"))
    assert [Requirement.model_validate(row).model_dump(mode="json") for row in original] == original
    item = Requirement(id="invalid", text="非法版本的校验", tests=(NODE,), instances=INSTANCES)
    with pytest.raises(ValueError, match="重复"):
        Requirement(id="invalid", text=item.text, tests=item.tests, instances=INSTANCES + INSTANCES)
    subset = Requirement(id="subset", text=item.text, tests=item.tests, instances=INSTANCES[:1])
    with pytest.raises(ValueError, match="预期测试实例必须一致"):
        CloseoutConfig(coverage=True, requirements=(item, subset))

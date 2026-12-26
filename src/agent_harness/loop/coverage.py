"""将事先批准的公开 pytest 节点映射到需求证据，拒绝跳过、漏收集或过期结果。"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from agent_harness.closeout import CloseoutConfig, Evidence, NodeCheck, Requirement
from agent_harness.loop.verifier import attempt_timeout, dependency_failure
from agent_harness.sandbox.candidate import Candidate, CandidateDrift, freeze_candidate
from agent_harness.sandbox.workspace import SandboxWorkspace
from agent_harness.tools.permissions import PermissionLevel, PermissionPolicy


def _mapping_digest(item: Requirement) -> str:
    payload = json.dumps(item.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _evidence(item: Requirement, revision: int, step: int, checks: tuple[NodeCheck, ...],
              provenance: dict[str, str]) -> Evidence:
    states = [check.reason for check in checks]
    if not states:
        status, detail = "unverified", "manual"
    elif "failed" in states:
        status, detail = "failed", "assertion"
    elif any(value != "passed" for value in states):
        status, detail = "unverified", next(value for value in states if value != "passed")
    else:
        status, detail = "verified", "pytest"
    return Evidence(
        revision=revision, step=step, status=status, tests=item.tests, reason=detail,
        checks=checks, checked_at=datetime.now(timezone.utc).isoformat(),
        mapping_digest=_mapping_digest(item), **provenance,
    )


def _read_cases(report: Path, nodes: set[str]) -> dict[str, list[tuple[str, str]]]:
    if not report.is_file() or report.is_symlink() or report.stat().st_size > 4_000_000:
        raise ValueError("没有可信的 JUnit 报告")
    outcomes: dict[str, list[tuple[str, str]]] = defaultdict(list)
    suite = ElementTree.parse(report)
    for case in suite.iter("testcase"):
        file = case.get("file", "").replace("\\", "/")
        instance = f'{file}::{case.get("name", "")}'
        node = instance.partition("[")[0]
        if node not in nodes:
            raise ValueError("JUnit 返回了清单外的用例")
        if case.find("error") is not None:
            outcome = "error"
        elif case.find("failure") is not None:
            outcome = "failed"
        elif case.find("skipped") is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        outcomes[node].append((instance, outcome))
    return outcomes


def report_instances(report: Path, nodes: set[str]) -> dict[str, str]:
    """读取真实 legacy JUnit 的完整实例，供公开题库冻结时使用。"""
    cases = _read_cases(report, nodes)
    if set(cases) != nodes:
        raise ValueError("JUnit 未覆盖全部预期函数")
    result = {}
    for group in cases.values():
        for instance, outcome in group:
            if instance in result:
                raise ValueError("JUnit 返回了重复的测试实例")
            result[instance] = outcome
    return result


def _classify(node: str, observed: list[tuple[str, str]], expected: tuple[str, ...]) -> str:
    names = [name for name, _ in observed]
    if not names:
        return "not_collected"
    if len(set(names)) != len(names):
        return "duplicate_instance"
    if expected:
        if set(names) - set(expected):
            return "unexpected_instance"
        if set(expected) - set(names):
            return "missing_instance"
    outcomes = {status for _, status in observed}
    if "failed" in outcomes:
        return "failed"
    if "error" in outcomes:
        return "error"
    if "skipped" in outcomes:
        return "skipped"
    if not expected and names != [node]:
        return "observed_only"
    return "passed"


def node_results(report: Path, nodes: set[str], expected: dict[str, tuple[str, ...]] | None = None) -> dict[str, str]:
    cases = _read_cases(report, nodes)
    return {node: _classify(node, cases[node], (expected or {}).get(node, ())) for node in sorted(nodes)}


async def _verify_file(candidate: Candidate, name: str, expected: dict[str, tuple[str, ...]],
                       deadline: float) -> dict[str, NodeCheck]:
    """文件之间不共享收集状态或可写副本。对照与重试共用这次授权及截止时间。"""
    started = monotonic()
    attempts = 0
    baseline_checked = False
    cases: dict[str, list[tuple[str, str]]] = {}
    tampered: tuple[str, ...] = ()

    async def run(*, baseline: bool = False) -> tuple[str, str | None]:
        nonlocal attempts, baseline_checked, cases
        if deadline <= monotonic():
            return "timeout", None
        with candidate.workspace(baseline=baseline, original_tests=True) as clean:
            try:
                path = clean.resolve_path(name)
            except (OSError, RuntimeError):
                return "invalid_path", None
            if clean.to_relative_posix(path) != name or not path.is_file():
                return "missing_file", None
            with TemporaryDirectory(prefix=".evidence-", dir=clean.root) as folder:
                report = Path(folder) / "result.xml"
                remaining = deadline - monotonic()
                if not baseline:
                    remaining = attempt_timeout(remaining, initial=attempts == 0)
                if remaining <= 0:
                    return "timeout", None
                attempts += 1
                baseline_checked |= baseline
                result = await clean.run_pytest(
                    ["-q", "--rootdir=.", "-o", "junit_family=legacy",
                     f"--junitxml={clean.to_relative_posix(report)}", *sorted(expected)],
                    timeout_sec=remaining,
                )
                if result.timed_out:
                    return "timeout", None
                if result.exit_code not in {0, 1}:
                    dependency = dependency_failure(result.stdout + "\n" + result.stderr)
                    reason = "not_collected" if result.exit_code == 5 else "collection_or_runtime_error"
                    return reason, dependency
                if baseline:
                    return "", None
                try:
                    cases = _read_cases(report, set(expected))
                except (ParseError, DefusedXmlException, ValueError, OSError):
                    return "invalid_report", None
                if result.exit_code and not any(
                    status in {"failed", "error"} for group in cases.values() for _, status in group
                ):
                    return "nonzero_exit", None
                return "", None

    try:
        reason, dependency = await run()
        if reason == "timeout" and attempts == 1 and attempt_timeout(deadline - monotonic(), initial=False):
            reason, dependency = await run()
        if dependency and monotonic() < deadline:
            _, control_dependency = await run(baseline=True)
            if control_dependency == dependency:
                reason = "pytest_environment"
    except CandidateDrift as exc:
        reason, tampered = exc.reason, tuple(exc.files)
    elapsed = round((monotonic() - started) * 1000, 3)
    return {
        node: NodeCheck(
            node=node, reason=reason or _classify(node, cases.get(node, []), instances),
            expected=instances, observed=tuple(cases.get(node, [])), attempts=attempts,
            baseline_checked=baseline_checked, duration_ms=elapsed, tampered_files=tampered,
        )
        for node, instances in expected.items()
    }


async def verify_requirements(box: SandboxWorkspace, items: tuple[Requirement, ...],
                              revision: int, step: int, policy: PermissionPolicy, timeout: float, *,
                              previous: Mapping[str, Evidence] | None = None,
                              expected_digest: str | None = None,
                              before_execute: Callable[[str], None] | None = None) -> tuple[dict[str, Evidence], bool]:
    """保留同一版本、同一映射的逐项记录。返回是否确实启动过本次检查。"""
    CloseoutConfig(coverage=True, requirements=items)
    provenance: dict[str, str] = {}
    ran = False

    def invalidated(exc: CandidateDrift):
        return {
            item.id: _evidence(item, revision, step, tuple(
                NodeCheck(node=node, expected=item.expected(node), reason=exc.reason, tampered_files=exc.files)
                for node in item.tests
            ), provenance)
            for item in items
        }, ran

    try:
        candidate = freeze_candidate(box)
        provenance = dict(candidate_digest=candidate.digest, baseline_digest=candidate.baseline_digest,
                          changes_digest=candidate.changes_digest, tests_digest=candidate.tests_digest,
                          environment_digest=candidate.environment_digest)
        if expected_digest is not None and candidate.digest != expected_digest:
            raise CandidateDrift(list(candidate.changes))
    except CandidateDrift as exc:
        return invalidated(exc)

    retained = {}
    groups: dict[str, dict[str, tuple[str, ...]]] = defaultdict(dict)
    for item in items:
        prior = (previous or {}).get(item.id)
        if (prior and prior.status != "pending" and prior.revision == revision
                and prior.mapping_digest == _mapping_digest(item)
                and all(getattr(prior, key) == value for key, value in provenance.items())):
            retained[item.id] = prior
        else:
            for node in item.tests:
                groups[node.partition("::")[0]][node] = item.expected(node)

    checks: dict[str, NodeCheck] = {}
    if groups:
        decision = await policy.authorize("run_pytest", PermissionLevel.HIGH_RISK, {
            "targets": sorted(n for group in groups.values() for n in group), "purpose": "requirement_coverage",
            "revision": revision, "candidate_digest": candidate.digest, "timeout_sec": timeout,
            "timeout_retries": 1, "dependency_baseline": True,
        })
        if decision.allowed and before_execute is not None:
            before_execute("coverage")
        deadline = monotonic() + timeout
        for index, (name, group) in enumerate(sorted(groups.items())):
            if not decision.allowed:
                checks.update({node: NodeCheck(node=node, expected=instances, reason="permission_denied")
                               for node, instances in group.items()})
                continue
            # 每个剩余文件均保留执行机会，先完成的文件把余量让给后面的文件。
            now = monotonic()
            file_deadline = now + (deadline - now) / (len(groups) - index)
            batch = await _verify_file(candidate, name, group, file_deadline)
            ran |= any(check.attempts for check in batch.values())
            checks.update(batch)
        try:
            if freeze_candidate(box).digest != candidate.digest:
                raise CandidateDrift(list(candidate.changes))
        except CandidateDrift as exc:
            return invalidated(exc)
    return {
        item.id: retained.get(item.id) or _evidence(
            item, revision, step, tuple(checks[node] for node in item.tests), provenance,
        )
        for item in items
    }, ran

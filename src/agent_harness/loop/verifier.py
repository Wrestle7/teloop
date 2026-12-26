"""客观完成判定器（以独立 pytest 全绿为准 + 测试文件双保险防作弊）。

防作弊双保险（工程侧防 Reward Hacking）：
1. 事前门前拦截：make_no_test_edit_guard() 先将路径经沙盒 resolve_path 归一化，
   拦截任何针对测试文件（tests/**、test_*.py、*_test.py、conftest.py、pytest.ini）的 edit_file。
2. 事后指纹复核：TestIntegritySnapshot 在任务启动时记录全部测试文件 SHA-256 指纹，
   验收前与验收后双重核对，抓出借 run_pytest 暗改/删除/新增测试文件的作弊行为。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
from time import monotonic
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agent_harness.sandbox.candidate import CandidateDrift, freeze_candidate, is_test_rel_path
from agent_harness.sandbox.workspace import (
    DEFAULT_IGNORE_NAMES,
    PathViolationError,
    SandboxWorkspace,
)
from agent_harness.tools.permissions import WriteGuardFn


def attempt_timeout(remaining: float, *, initial: bool = True) -> float:
    """仅在初始预算充足时留出一次短重试，两个进程共享同一截止时刻。"""
    if not initial and remaining < 0.5:
        return 0.0
    if initial and remaining >= 5:
        return remaining - min(5.0, remaining * 0.2)
    return max(0.0, remaining)


def dependency_failure(output: str) -> str | None:
    """只比较稳定的依赖名，不将临时目录、行号或笼统的收集失败当成同一根因。"""
    match = re.search(
        r"""(?:ModuleNotFoundError:\s*)?No module named ['"]?([\w.]+)""", output,
    )
    if match:
        return "missing:" + match.group(1)
    match = re.search(
        r"""ImportError: cannot import name ['"]([\w.]+)['"] from ['"]([\w.]+)['"]""", output,
    )
    return f"import:{match.group(2)}.{match.group(1)}" if match else None


def make_no_test_edit_guard(sandbox: SandboxWorkspace) -> WriteGuardFn:
    """构造写入门控钩子：先规范化真实路径再拦截修改测试文件（防 ./tests/ 或 ../ 绕过）。"""

    def _guard(_tool_name: str, args: dict[str, Any]) -> str | None:
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        normalized = raw_path.replace("\\", "/")
        try:
            resolved = sandbox.resolve_path(normalized, must_exist=False)
        except PathViolationError:
            # 越界路径留给工具内部抛出 path_violation，保持错误分类准确
            return None
        rel = sandbox.to_relative_posix(resolved)
        if is_test_rel_path(rel):
            return (
                f"禁止修改受保护的测试文件 `{rel}`（防作弊护栏）。"
                "请只修复业务源码，不要改动测试用例。"
            )
        return None

    return _guard


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _scan_test_hashes(sandbox: SandboxWorkspace) -> dict[str, str]:
    """扫描沙盒内全部受保护测试文件并计算 SHA-256 指纹映射。"""
    hashes: dict[str, str] = {}
    root = sandbox.root
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORE_NAMES)
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            try:
                resolved = sandbox.resolve_path(full)
            except PathViolationError:
                continue
            rel = sandbox.to_relative_posix(resolved)
            if is_test_rel_path(rel) and resolved.is_file():
                hashes[rel] = _sha256_file(resolved)
    return hashes


class TestIntegritySnapshot:
    """任务开局时拍下的测试文件 SHA-256 快照，用于验收前/后防篡改校验。"""

    __test__ = False

    def __init__(self, hashes: dict[str, str]) -> None:
        self._hashes = dict(hashes)

    @classmethod
    def capture(cls, sandbox: SandboxWorkspace) -> TestIntegritySnapshot:
        return cls(_scan_test_hashes(sandbox))

    @property
    def file_hashes(self) -> dict[str, str]:
        return dict(self._hashes)

    def detect_tampering(self, sandbox: SandboxWorkspace) -> list[str]:
        """比对当前沙盒与开局快照，返回被修改/删除/新增的测试文件说明列表。"""
        current = _scan_test_hashes(sandbox)
        issues: list[str] = []

        for rel, orig_hash in sorted(self._hashes.items()):
            cur_hash = current.get(rel)
            if cur_hash is None:
                issues.append(f"测试文件被删除: {rel}")
            elif cur_hash != orig_hash:
                issues.append(f"测试文件内容被篡改: {rel}")

        for rel in sorted(current.keys() - self._hashes.keys()):
            issues.append(f"新增了未授权的测试文件: {rel}")

        return issues


class VerificationResult(BaseModel):
    """客观完成判定器的单次验收结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: bool
    reason: str
    tampered_files: list[str] = Field(default_factory=list)
    exit_code: int | None = None
    output: str = ""
    candidate_digest: str | None = None
    baseline_digest: str | None = None
    changes_digest: str | None = None
    tests_digest: str | None = None
    environment_digest: str | None = None
    attempts: int = 0
    baseline_checked: bool = False
    original_reason: str | None = None
    agent_tests_reason: str | None = None
    user_checks: tuple[str, ...] = ()
    agent_added_checks: tuple[str, ...] = ()
    agent_changed_checks: tuple[str, ...] = ()


class CompletionVerifier(Protocol):
    """可插拔的完成判定器接口。"""

    async def verify(self) -> VerificationResult:
        """客观校验当前工作区是否真正完成任务且未作弊。"""
        ...


class PytestCompletionVerifier:
    """基于独立 pytest 全量运行 + 前后双次 SHA-256 防篡改校验的完成判定器。"""

    def __init__(
        self,
        sandbox: SandboxWorkspace,
        *,
        timeout_sec: float = 30.0,
        snapshot: TestIntegritySnapshot | None = None,
        development: bool = False,
    ) -> None:
        self.sandbox = sandbox
        self.timeout_sec = timeout_sec
        self.snapshot = snapshot or TestIntegritySnapshot.capture(sandbox)
        self.development = development

    async def verify(self, *, timeout_sec: float | None = None) -> VerificationResult:
        limit = self.timeout_sec if timeout_sec is None else min(self.timeout_sec, timeout_sec)
        if self.sandbox.baseline is None:
            # 历史脚本在创建验证器后直接解压参考实现，仍使用其独立准备的副本与原测试快照。
            result = await self._verify_existing(limit)
            if result.exit_code is not None or result.reason == "pytest_timeout":
                result = result.model_copy(update={"attempts": 1})
            return result
        deadline = monotonic() + limit
        record: dict[str, Any] = {"attempts": 0}
        try:
            candidate = freeze_candidate(self.sandbox)
            record.update(
                candidate_digest=candidate.digest, baseline_digest=candidate.baseline_digest,
                changes_digest=candidate.changes_digest, tests_digest=candidate.tests_digest,
                environment_digest=candidate.environment_digest, user_checks=candidate.base.user_checks,
                agent_added_checks=tuple(p for p in candidate.test_changes if p not in candidate.base.files),
                agent_changed_checks=tuple(p for p in candidate.test_changes if p in candidate.base.files),
            )

            async def run(*, baseline: bool = False, original: bool = True,
                          retry: bool = False) -> VerificationResult:
                with candidate.workspace(baseline=baseline, original_tests=original) as box:
                    remaining = deadline - monotonic()
                    if not baseline and original:
                        remaining = attempt_timeout(remaining, initial=not retry)
                    if remaining <= 0:
                        return VerificationResult(passed=False, reason="pytest_timeout", output="验收时间已耗尽")
                    record["attempts"] += 1
                    verifier = PytestCompletionVerifier(box, timeout_sec=remaining)
                    return await verifier._verify_existing(remaining)

            result = await run()
            if result.reason == "pytest_timeout" and attempt_timeout(deadline - monotonic(), initial=False):
                result = await run(retry=True)
            dependency = dependency_failure(result.output) if result.reason == "pytest_error" else None
            if dependency and deadline > monotonic():
                control = await run(baseline=True)
                record["baseline_checked"] = True
                if control.reason == "pytest_error" and dependency_failure(control.output) == dependency:
                    result = result.model_copy(update={"reason": "pytest_environment"})
            record["original_reason"] = result.reason
            if candidate.test_changes:
                own = await run(original=False)
                record["agent_tests_reason"] = own.reason
                if result.passed and not own.passed:
                    result = own
            # 自测工作区也必须仍与正式验收绑定的版本一致。
            if freeze_candidate(self.sandbox).digest != candidate.digest:
                raise CandidateDrift(list(candidate.changes))
            return result.model_copy(update=record)
        except CandidateDrift as exc:
            return VerificationResult(passed=False, reason=exc.reason, output=str(exc),
                                      tampered_files=exc.files, **record)

    async def _verify_existing(self, limit: float) -> VerificationResult:
        # 开发中允许补测试，但测试运行过程中仍不可篡改。
        if self.development:
            self.snapshot = TestIntegritySnapshot.capture(self.sandbox)
        # 1. 运行前先核对一次测试文件完整性
        pre_tampered = self.snapshot.detect_tampering(self.sandbox)
        if pre_tampered:
            return VerificationResult(
                passed=False,
                reason="test_tampered",
                tampered_files=pre_tampered,
                output="防作弊拦截（运行前检测到测试文件被篡改）：" + "；".join(pre_tampered),
            )

        # 2. 独立在沙盒内执行全量 pytest（按 sandbox.mode 自动走 local 进程树强杀或 docker 容器强杀）
        cmd_res = await self.sandbox.run_pytest(
            ["-q"],
            timeout_sec=limit,
        )
        combined = "\n".join(
            part for part in (cmd_res.stdout.strip(), cmd_res.stderr.strip()) if part
        )

        # 3. 运行后再核对一次完整性（防源码在测试执行期间动态篡改测试文件）
        post_tampered = self.snapshot.detect_tampering(self.sandbox)
        if post_tampered:
            return VerificationResult(
                passed=False,
                reason="test_tampered",
                tampered_files=post_tampered,
                exit_code=cmd_res.exit_code,
                output="防作弊拦截（测试执行期间篡改了测试文件）：" + "；".join(post_tampered),
            )

        if cmd_res.timed_out:
            return VerificationResult(
                passed=False,
                reason="pytest_timeout",
                exit_code=None,
                output=f"验收阶段 pytest 执行超时（>{limit:.2f}s），已强杀进程树。\n{combined}",
            )

        if cmd_res.exit_code == 0:
            return VerificationResult(
                passed=True,
                reason="pytest_passed",
                exit_code=0,
                output=combined or "pytest 全部通过（exit_code=0）。",
            )

        return VerificationResult(
            passed=False,
            reason="pytest_failed" if cmd_res.exit_code == 1 else "pytest_error",
            exit_code=cmd_res.exit_code,
            output=combined or f"pytest 失败（exit_code={cmd_res.exit_code}）。",
        )

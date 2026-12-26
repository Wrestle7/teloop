"""盲测公开目标、公开必验和隔离终审。每个范围在全新候选副本中运行。"""
from __future__ import annotations

import ast
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from agent_harness.loop.coverage import report_instances
from agent_harness.sandbox.candidate import Candidate
from scripts.study_report import require

IMAGE = "sha256:1d7343d1f50c34ff098d20413db6addbbcdd36730874da96032b86f22350f99e"
PUBLIC = "acceptance/test_public.py"
REQUIREMENTS = "requirements_public/test_requirements.py"
HIDDEN = "hidden_tests/test_hidden.py"
SCOPES = {"public": PUBLIC, "requirements": REQUIREMENTS, "hidden": HIDDEN}
TARGET = PUBLIC + "::test_target"
REGRESSION = PUBLIC + "::test_regression"


class CheckError(ValueError):
    """供独立评分器区分未完成的终验与实际行为失败，不传播终审文本。"""

    def __init__(self, scope: str, reason: str, detail: str):
        self.scope = scope
        self.reason = reason
        super().__init__(f"{scope} {reason}" + ("" if scope == "hidden" else " " + detail))


def check_nodes(tests: dict[str, bytes], requirements: list[dict]) -> dict[str, list[str]]:
    expected = {}
    for scope, path in SCOPES.items():
        tree = ast.parse(tests[path], filename=path)
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
        names = sorted(f"{path}::{f.name}" for f in functions)
        require(len(set(names)) == len(names) >= 2 and all(
            not (f.decorator_list or f.args.args or f.args.vararg or f.args.kwarg or
                 f.args.kwonlyargs or f.args.posonlyargs) for f in functions
        ), f"{path} 须包含至少两个不同的无参测试")
        if scope == "public":
            require(set(names) == {TARGET, REGRESSION}, "公开目标和相邻回归不完整")
            regression = next(n for n in functions if n.name == "test_regression")
            require(any(isinstance(n, ast.Attribute) and n.attr == "__file__" for n in ast.walk(regression)),
                    "请在回归用例中核对工作副本的导入路径")
        if scope == "requirements":
            require(set(names) == {node for r in requirements for node in r["tests"]},
                    "必验项须与实际函数完全对应")
        expected[scope] = names
    return expected


def read_outcomes(report: Path, nodes: list[str], exit_code: int) -> dict[str, str]:
    require(report.resolve() == report.absolute(), "JUnit 路径已重定向")
    outcomes = report_instances(report, set(nodes))
    require(sorted(outcomes) == nodes and set(outcomes.values()) <= {"passed", "failed"},
            "运行实例不完整、有跳过或收集异常")
    require(exit_code == int("failed" in outcomes.values()), "JUnit 与 pytest 退出码不一致")
    # 必须能在相应测试内定位到行为断言。导入、依赖、收集错误及意外业务异常均不能算基线命中。
    for item in ElementTree.parse(report).iter("testcase"):
        failure = item.find("failure")
        if failure is None:
            continue
        message = failure.get("message", "")
        filename = item.get("file", "").replace("\\", "/")
        require(message.startswith(("assert ", "AssertionError", "Failed: DID NOT RAISE"))
                and filename + ":" in (failure.text or "").replace("\\", "/"),
                f"{item.get('name')} 不是可定位的预期行为断言 {message[:320]}")
        outcomes[f"{filename}::{item.get('name')}"] = "assertion"
    return {node: outcomes[node] for node in nodes}


async def run_checks(candidate: Candidate, expected: dict[str, list[str]], *,
                     hidden_root: Path, hidden_digest: str, timeout: float = 90) -> dict[str, dict[str, str]]:
    """按被冻结的完整预期实例重新计算，终审材料只在最后一次独立装配时可见。"""
    require(candidate.mode == "docker" and candidate.image == IMAGE, "盲测必须使用固定 Docker 镜像")
    checks = {}
    for scope in SCOPES:
        hidden = scope == "hidden"
        with candidate.workspace(hidden_root=hidden_root if hidden else None,
                                 hidden_digest=hidden_digest if hidden else None) as clean:
            require((clean.root / "hidden_tests").exists() == hidden, "隐藏目录隔离失败")
            with TemporaryDirectory(prefix=".checks-", dir=clean.root) as work:
                report = Path(work) / "result.xml"
                args = ["-q", "--tb=short", "--rootdir=.", "-o", "junit_family=legacy",
                        "--junitxml=" + clean.to_relative_posix(report)]
                if scope != "public":
                    args.append(SCOPES[scope].split("/")[0])
                result = await clean.run_pytest(args, timeout_sec=timeout)
                if result.timed_out:
                    raise CheckError(scope, "timeout", "")
                if result.exit_code not in (0, 1):
                    raise CheckError(scope, "collection_or_runtime_error",
                                     f"{result.exit_code}\n{result.stdout[-1800:]}\n{result.stderr[-800:]}")
                try:
                    checks[scope] = read_outcomes(report, expected[scope], result.exit_code)
                except (OSError, ValueError, ParseError, DefusedXmlException) as exc:
                    raise CheckError(scope, "invalid_evidence", str(exc)) from None
    return checks


def verify_outcomes(checks: dict, expected: dict[str, list[str]], *, reference: bool) -> None:
    require(set(checks) == set(SCOPES), "检查范围不完整")
    for scope, outcomes in checks.items():
        require(sorted(outcomes) == expected[scope], f"{scope} 实例不全")
        statuses = set(outcomes.values())
        if reference:
            require(statuses == {"passed"}, f"{scope} 参考有失败 {outcomes}")
        elif scope == "public":
            require(outcomes == {TARGET: "assertion", REGRESSION: "passed"},
                    f"目标或相邻回归未按预期复现 {outcomes}")
        elif scope == "requirements":
            require("assertion" in statuses and statuses <= {"passed", "assertion"},
                    f"原版未暴露必验失败 {outcomes}")
        else:
            require(statuses == {"assertion", "passed"}, f"终审缺少独立失败和相邻回归 {outcomes}")


def requirement_status(checks: dict, requirements: list[dict]) -> dict[str, str]:
    return {
        item["id"]: "verified" if all(checks["requirements"][node] == "passed"
                                      for node in item["tests"]) else "failed"
        for item in requirements
    }


def proof(candidate: Candidate, checks: dict, requirements: list[dict]) -> dict:
    return dict(baseline_digest=candidate.baseline_digest, tests_digest=candidate.tests_digest,
                environment_digest=candidate.environment_digest, changes_digest=candidate.changes_digest,
                candidate_digest=candidate.digest, checks=checks,
                requirements=requirement_status(checks, requirements))

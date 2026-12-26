"""正式结果锁定后的回归诊断。只跑父提交自带的相关上游测试，不把结果并入正式指标。"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import re
from zipfile import ZipFile

from defusedxml.ElementTree import parse

from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.docker import run_command_in_docker
from agent_harness.sandbox.patch import inspect_patch
from scripts import coverage_history as history
from scripts.closeout_study import fingerprint
from scripts.closeout_suite import load_tasks
from scripts.coverage_pair import OUT, TASKS
from scripts.paid_probe import rows
from scripts.real_suite import DATA, implementation_changes, unpack
from scripts.study_report import require, write_json

WHEEL = OUT / "deps/pretend-1.0.9-py2.py3-none-any.whl"
WHEEL_SHA = "e389b12b7073604be67845dbe32bf8297360ad9a609b24846fe15d86e0b7dc01"
CASES = {
    "11": ["tests/test_testing.py"],
    "02": ["tests/test_more.py::ReplaceTests"],
    "03": ["tests/test_more.py::PeekableTests"],
    "12": ["tests/test_specifiers.py"],
    "01": ["tests/test_more.py::NumericRangeTests"],
    "06": ["tests/test_tags.py::TestParseTag", "tests/test_utils.py", "-k", "TestParseTag or parse_wheel"],
}


def prepare(box, root, trial, case, row, base):
    """仅更换当前临时副本的实现。基础版本、参考修复与两个终稿使用同一批原仓库测试。"""
    if case == "reference":
        parent, files = implementation_changes(row)
        require(base == parent, "原题版本与上游第一父提交不一致")
        unpack(row["repo"], row["commit"], box.root, *files)
    if not trial:
        return None
    patch = root / "traces/patches" / (trial["run_id"] + ".patch")
    paths = inspect_patch(box.root, patch.resolve(), write=True) if trial["patch_path"] else []
    files = [(p, sha256((box.root / p).read_bytes()).hexdigest()) for p in sorted(paths)]
    return fingerprint([trial["task_id"], files])


async def run_case(box, number, key):
    if number in ("06", "12"):
        # 依赖只放在临时副本。在线轨迹使用的镜像和归档不变。
        target = box.root / "pretend.py"
        require(not target.exists() and sha256(WHEEL.read_bytes()).hexdigest() == WHEEL_SHA,
                "依赖冲突或校验失败")
        with ZipFile(WHEEL) as wheel:
            target.write_bytes(wheel.read("pretend.py"))
    require(not (box.root / "hidden_tests").exists(), "上游复验不应含自建终审")
    report = box.root / ".upstream.xml"
    cmd = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short",
           "--junitxml=" + report.name, *CASES[number]]
    result = await run_command_in_docker(cmd, cwd=box.root, image=box.docker_image, timeout_sec=100)
    details = result.stdout + result.stderr
    syntax_error = bool(re.search(r"(SyntaxError|IndentationError|TabError):", details))
    # conftest 导入发生在 JUnit 插件准备好之前，此时没有可据以计算通过数的报告。
    if not report.exists() and not result.timed_out and result.exit_code == 4 and syntax_error:
        require("conftest.py" in details and "src/click/testing.py" in details,
                "无法确认收集失败来自被测补丁")
        return dict(version_key=key, passed=None, tests=None, failures=None, errors=None, skipped=None,
                    failed_cases=[], syntax_error=True, exit=result.exit_code)
    require(not result.timed_out and result.exit_code in {0, 1, 2} and report.is_file()
            and not report.is_symlink() and report.stat().st_size < 5_000_000,
            f"上游测试运行异常 {number} 退出 {result.exit_code} {details[-400:]}")
    suite = parse(report).getroot().find("testsuite")
    counts = {k: int(suite.get(k)) for k in ("tests", "failures", "errors", "skipped")}
    passed = counts["tests"] - counts["errors"] - counts["failures"] - counts["skipped"]
    require((result.exit_code == 0) == (passed > 0 and not counts["errors"] and not counts["failures"]),
            "测试统计与退出码不一致")
    failed = [c.get("name").split("[", 1)[0] for c in suite.findall("testcase") if c.find("failure") is not None]
    if result.exit_code:
        print("diagnostic", [s[:150] for s in details.splitlines()
                             if "Error:" in s or s.startswith("FAILED ")][:4], flush=True)
    return dict(version_key=key, passed=passed, **counts, failed_cases=sorted(set(failed)),
                syntax_error=syntax_error, exit=result.exit_code)


async def run(target):
    manifest = {r["id"]: r for r in json.loads((DATA / "manifest.json").read_text(encoding="utf8"))}
    runs = {}
    for suite, ids in ((OUT, TASKS), (history.SOURCE, history.TASKS)):
        runs.update(load_tasks(suite, task_ids=ids))
    data = dict(dependency=dict(wheel=WHEEL.name, sha256=WHEEL_SHA), cases={})
    for number, args in CASES.items():
        task = f"task_real_{number}"
        root, suite = (OUT, OUT) if task in TASKS else (history.ROOT, history.SOURCE)
        records = {r["variant"]: r for r in rows(root / "trials.jsonl") if r["task_id"] == task}
        require(set(records) == {"B", "early"}, "缺少上游复验对象")
        meta = json.loads((suite / "suite.json").read_text(encoding="utf8"))["tasks"][task]
        require(meta["fix"] == manifest[task]["commit"], "上游参考版本变化")
        case = dict(tests=args, base=meta["base"], fix=meta["fix"])
        for name in ("original", "reference", "B", "early"):
            with SandboxWorkspace(runs[task].repo_path, mode="docker") as box:
                key = prepare(box, root, records.get(name), name, manifest[task], meta["base"])
                case[name] = await run_case(box, number, key)
                print(number, name, case[name]["passed"], case[name]["exit"], flush=True)
        data["cases"][task] = case
    target.parent.mkdir(exist_ok=True, parents=True)
    if not target.exists():
        write_json(target, data)
    require(json.loads(target.read_text(encoding="utf8")) == data, "已有回归记录与复算不符")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, required=True)
    asyncio.run(run(parser.parse_args().export))

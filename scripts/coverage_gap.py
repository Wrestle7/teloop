"""事后机制诊断。回放真实首版及后续修复，交卷由离线诊断器发起，不算模型交付。"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import NamedTuple

from defusedxml.ElementTree import parse

from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig
from agent_harness.loop import PytestCompletionVerifier, make_no_test_edit_guard
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.coverage import verify_requirements
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.tools import AutoApprovePolicy
from agent_harness.trace import JsonlTraceWriter, read_trace
from scripts.closeout_counterexample import edit
from scripts.closeout_study import fingerprint
from scripts.closeout_suite import PUBLIC, legacy_mapping, load_tasks
from scripts.coverage_pair import OUT, SETTINGS, TASKS, read_trials
from scripts.coverage_upstream import prepare
from scripts.paid_probe import rows
from scripts.probe_audit import successful_edits
from scripts.real_suite import DATA
from scripts.study_report import require, write_json

TASK = "task_real_03"
ADAPTER = PUBLIC / "03/upstream_adapter.py"
EXTRA = "requirements_public/test_upstream.py::test_slicing_reset"


class DiagnosticHashes(NamedTuple):
    raw_sha256: str
    lf_sha256: str


def diagnostic_hashes(source: Path) -> DiagnosticHashes:
    """仅用于第 02、03 题诊断脚本。历史归档使用 LF，运行时另记本地原始摘要。"""
    raw = source.read_bytes()
    return DiagnosticHashes(sha256(raw).hexdigest(), sha256(raw.replace(b"\r\n", b"\n")).hexdigest())


def archive_digest(source: Path) -> str:
    hashes = diagnostic_hashes(source)
    print(source.name, "raw_sha256", hashes.raw_sha256, "lf_sha256", hashes.lf_sha256)
    return hashes.lf_sha256


async def iterator_probe():
    """保留原用例，只给非空替换要求加一次性迭代器。用 JUnit 记录两种输入的实际输出。"""
    name = "task_real_02"
    source = PUBLIC / "02/iterator_probe.py"
    node = "requirements_public/test_iterator.py::test_nonempty_iterator"
    task = load_tasks(OUT, task_ids=TASKS)[name]
    manifest = json.loads((DATA / "manifest.json").read_text(encoding="utf8"))
    row = next(m for m in manifest if m["id"] == name)
    base = json.loads((OUT / "suite.json").read_text(encoding="utf8"))["tasks"][name]["base"]
    trials = {r["variant"]: r for r in rows(OUT / "trials.jsonl") if r["task_id"] == name}
    require(set(trials) == {"B", "early"}, "第 02 题尚未配对")
    items = [r.model_dump(mode="json") for r in task.requirements]
    next(r for r in items if r["id"] == "normal")["tests"].append(node)
    mapped = legacy_mapping(name, task.repo_path, items)
    cases = {}
    for version in ("original", "reference", "B", "early"):
        with SandboxWorkspace(task.repo_path, mode="docker") as box:
            key = prepare(box, OUT, trials.get(version), version, row, base)
            copyfile(source, box.root / node.partition("::")[0])
            report = box.root / ".iterator.xml"
            result = await box.run_pytest(["-q", "-o", "junit_family=legacy", "--junitxml=" + report.name,
                                           node], timeout_sec=60)
            require(result.exit_code in (0, 1) and report.is_file() and not report.is_symlink(),
                    "迭代器回归未能执行")
            values = {p.get("name"): json.loads(p.get("value")) for p in parse(report).iter("property")
                      if p.get("name") in ("list", "iterator")}
            evidence, ran = await verify_requirements(box, mapped, 0, 0, AutoApprovePolicy(), 60)
            require(ran and len(values) == 2 and all(e.status in {"verified", "failed"} for e in evidence.values())
                    and (evidence["normal"].status == "verified") == (result.exit_code == 0),
                    "原始输出与逐项证据不一致")
            cases[version] = dict(version_key=key, **values, status={k: v.status for k, v in evidence.items()})
            print(version, values, cases[version]["status"], flush=True)
    return dict(task_id=name, node=node, probe_sha256=archive_digest(source), cases=cases)


async def replay(task, edits, expanded):
    items = [r.model_dump(mode="json") for r in task.requirements]
    if expanded:
        next(r for r in items if r["id"] == "slice")["tests"].append(EXTRA)
    mapped = legacy_mapping(TASK, task.repo_path, items)
    options = CloseoutConfig(coverage=True, early_coverage=True, requirements=mapped)
    cfg = AgentConfig(provider="ark", closeout=options, **SETTINGS)
    points = []
    with TemporaryDirectory(dir=OUT) as log, SandboxWorkspace(task.repo_path, mode="docker") as box:
        if expanded:
            copyfile(ADAPTER, box.root / EXTRA.partition("::")[0])
        policy = AutoApprovePolicy(write_guard=make_no_test_edit_guard(box))
        ctl = CompletionController(cfg, task.prompt, box, PytestCompletionVerifier(box, timeout_sec=60),
                                   policy, JsonlTraceWriter(Path(log), "slice"))
        for step, call in edits:
            ctl.observe(step, call, await edit(box, policy, step, call))
            require(not ctl.state.checked and not ctl.state.verified, "编辑后证据未失效")
            await ctl.after_tools(step)
            before_submit = ctl.state.coverage_runs
            verdict = await ctl.submit(step + 1)
            require(ctl.state.final_public and not (box.root / "hidden_tests").exists(), "公开验收异常")
            files = [(p, sha256(b).hexdigest()) for p, (a, b) in sorted(box.changes.items()) if a != b]
            points.append(dict(step=step, version_key=fingerprint([TASK, files]), checks_before_submit=before_submit,
                               checks_after_submit=ctl.state.coverage_runs, public=ctl.state.final_public,
                               status={k: v.status for k, v in ctl.state.evidence.items()},
                               accepted=verdict.passed, reason=verdict.reason))
    return points


async def run():
    task = load_tasks(OUT, task_ids=TASKS)[TASK]
    calls = {t.variant: successful_edits(read_trace(OUT / "traces" / (t.run_id + ".jsonl")))
             for t in read_trials(OUT) if t.task_id == TASK}
    require(calls["B"] == calls["early"][:1] and len(calls["early"]) == 2, "不再对应同一首版和第二次修复")
    old = await replay(task, calls["early"], False)
    new = await replay(task, calls["early"], True)
    require([p["version_key"] for p in old] == [p["version_key"] for p in new], "映射改变了回放文件")
    data = dict(task_id=TASK, node=EXTRA, adapter_sha256=archive_digest(ADAPTER),
                original=old, extended=new)
    for mode in ("original", "extended"):
        for p in data[mode]:
            print(mode, p["step"], p["status"], p["reason"])
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--iterator", action="store_true", help="诊断第 02 题一次性迭代器输入")
    args = parser.parse_args()
    data = asyncio.run(iterator_probe() if args.iterator else run())
    target = args.export
    target.parent.mkdir(exist_ok=True, parents=True)
    if not target.exists():
        write_json(target, data)
    require(json.loads(target.read_text(encoding="utf8")) == data, "已有诊断与复算不一致")

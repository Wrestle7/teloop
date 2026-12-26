"""冻结真实上游题的公开测试实例，并在两份断网副本上核实行为。"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import BenchmarkTask, build_trial_spec, run_hidden_tests_holdout
from agent_harness.loop.coverage import report_instances, verify_requirements
from agent_harness.loop.verifier import PytestCompletionVerifier, TestIntegritySnapshot
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.docker import DEFAULT_DOCKER_IMAGE
from agent_harness.sandbox.patch import inspect_patch
from agent_harness.tools import AutoApprovePolicy
from scripts.closeout_study import fingerprint
from scripts.closeout_suite import FROZEN, PUBLIC, bind_instances, hash_tree, load_tasks
from scripts.real_suite import DATA, ROOT, STRESS_EXCLUSION, check_origin, implementation_changes, prepare, task_prompt, unpack
from scripts.study_report import require, write_json

VERSION = "public-v2"
OUT = ROOT / ".tmp_sandbox/upgrade/c3"
ARCHIVE = DATA / "results/20261215-coverage/results.json"
ORIGINS = DATA / "results/20261214/validation.json"
COVERAGE = (ROOT / "runs/coverage-1215", {"B", "early"})
RETENTION = (ROOT / "runs/study-retention-1214", {"retained", "off"})
HISTORY_TASKS = {
    "02": COVERAGE, "03": COVERAGE, "05": RETENTION, "12": COVERAGE,
    "13": RETENTION, "15": (RETENTION[0], {"compact", "retained"}), "18": RETENTION,
}
EXTRA = {
    "02": ("normal", "iterator_probe.py", "test_iterator.py::test_nonempty_iterator"),
    "03": ("slice", "upstream_adapter.py", "test_upstream.py::test_slicing_reset"),
    "05": ("stable", "threaded_probe.py", "test_threaded.py::test_threaded_series"),
    "13": ("deferred", "message_probe.py", "test_message.py::test_plain_message"),
}
PROMPT_DETAILS = {
    "13": " 未指定的 message 只包含异常参数的原始文本。首次读取也不得调用子类的 __str__，"
          "子类在展示时仍可额外标注位置。",
    "15": " 构建辅助文件指 Makefile、MANIFEST.in、setup.cfg 和 tox.ini。"
          "保留 .github 工作流和 .readthedocs.yaml，排除 docs/_build 下的产物。",
}


def public_files(number: str) -> dict[str, Path]:
    source = PUBLIC / number
    main = "terminal_probe.py" if number == "18" else "test_requirements.py"
    files = {"requirements_public/test_requirements.py": source / main}
    if number in EXTRA:
        _, filename, node = EXTRA[number]
        files["requirements_public/" + node.partition("::")[0]] = source / filename
    if number in {"15", "16"}:
        files["requirements_public/conftest.py"] = PUBLIC / "build_sdist.py"
    return files


def mapping_for(number: str) -> list[dict]:
    items = json.loads((PUBLIC / number / "requirements.json").read_text(encoding="utf8"))
    if number in EXTRA:
        key, _, node = EXTRA[number]
        next(item for item in items if item["id"] == key)["tests"].append("requirements_public/" + node)
    return items


def text_digest(data: bytes) -> str:
    # 只归一化经过登记的公开文本，运行目录与补丁仍逐字节核对。
    return sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def check_hashes(number: str, *, folder: Path | None = None, exclude_stress: bool = False) -> dict[str, str]:
    files = {
        **public_files(number),
        "acceptance/test_public.py": DATA / "checks" / number / "test_public.py",
    }
    hashes = {name: text_digest(path.read_bytes()) for name, path in files.items()}
    if folder is not None:
        for name, digest in hashes.items():
            require(text_digest((folder / name).read_bytes()) == digest, f"{number} 装配文件不一致 {name}")
        ini = (folder / "pytest.ini").read_bytes()
    else:
        ini = (DATA / "pytest.ini").read_bytes() + (STRESS_EXCLUSION.encode() if exclude_stress else b"")
    hashes["pytest.ini"] = text_digest(ini)
    hashes["requirements.json"] = text_digest((PUBLIC / number / "requirements.json").read_bytes())
    if number == "18":
        hashes["legacy/test_requirements.py"] = text_digest((PUBLIC / number / "test_requirements.py").read_bytes())
    return hashes


def environment() -> dict:
    image = DEFAULT_DOCKER_IMAGE
    image_id, target = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", image], text=True,
    ).split()
    container = ["docker", "run", "--rm", "--network", "none", "--read-only",
                 "--tmpfs", "/teloop-pytest:rw,nosuid,size=64m", "-e", "TMPDIR=/teloop-pytest",
                 "-e", "PYTHONDONTWRITEBYTECODE=1", image_id, "python"]
    return dict(host=platform.system(), python=platform.python_version(),
                git=subprocess.check_output(["git", "--version"], text=True).strip(),
                image=image, image_id=image_id, target=target,
                sandbox_python=subprocess.check_output([*container, "--version"], text=True).strip(),
                pytest=subprocess.check_output([*container, "-m", "pytest", "--version"], text=True).strip())


def verify_report(report: dict) -> None:
    """仅用已提交的公开证据复核来源、实例和判定，独立于上游缓存与 Docker。"""
    rows = json.loads((DATA / "manifest.json").read_text(encoding="utf8"))
    origins = {item["id"]: item for item in json.loads(ORIGINS.read_bytes())}
    history = {(entry["trial"]["task_id"], entry["trial"]["variant"]): entry["versions"][-1]
               for entry in json.loads(ARCHIVE.read_bytes())["entries"] if entry["versions"]}
    retention = {(entry["task"], entry["variant"]): entry for entry in
                 json.loads(ORIGINS.with_name("trials.json").read_bytes()) if entry["study"] == "retention"}
    tasks = report["tasks"]
    require(report["pytest_template_sha256"] == text_digest((DATA / "pytest.ini").read_bytes()),
            "pytest 配置模板已变更")
    require(report["version"] == VERSION and len(tasks) == len(rows) == 20 and
            set(tasks) == {row["id"] for row in rows}, "题库版本或题号不完整")
    for row in rows:
        key, number = row["id"], row["id"][-2:]
        record = tasks[key]
        prompt = task_prompt(row) + PROMPT_DETAILS.get(number, "")
        require(record["fix"] == row["commit"] and
                all(record[k] == origins[key][k] for k in ("base", "fix", "changed")),
                f"{key} 与上游基线不一致")
        # 本版六个 Click 第一父提交均带有 not stress，离线时按这个冻结条件独立复算装配结果。
        require(record["checks"] == check_hashes(number, exclude_stress=row["repo"] == "click") and
                record["prompt_sha256"] == sha256(prompt.encode()).hexdigest(), f"{key} 题面或公开检查已改变")
        mapping = bind_instances(mapping_for(number), record["instances"])
        instances = {name for item in mapping for name in item.instances}
        require(record["instances"] == sorted(instances), f"{key} 有重复或未映射的实例")
        archived = record.get("history", {})
        arms = HISTORY_TASKS[number][1] if number in HISTORY_TASKS else set()
        require(set(archived) == arms, f"{key} 旧补丁不全")
        for version in ("original", "reference", *archived):
            result = archived[version] if version in archived else record[version]
            failed = set(result["failed_instances"])
            passed = version != "original"
            require(result["public"] is passed and result["regression"] is True and
                    result["public_reason"] == ("pytest_passed" if passed else "pytest_failed")
                    and isinstance(result["hidden"], bool), f"{key} {version} 缺少默认或独立验收")
            expected = {r.id: ("unverified" if not r.tests else
                               "failed" if failed.intersection(r.instances) else "verified") for r in mapping}
            require(result["requirements"] == expected and failed <= instances and
                    result["failed_instances"] == sorted(failed), f"{key} {version} 实例与需求判定不符")
            if version in archived and HISTORY_TASKS[number][0] == RETENTION[0]:
                # 旧 retention 公开归档只含公开结果和总判定，补丁原始摘要在本机回放时另验。
                old = retention[key, version]
                require(old["patch"] and result["public"] == old["public"] and
                        (result["public"] and result["hidden"]) == old["passed"],
                        f"{key} {version} 与旧评测结论不一致")
            elif version in archived:
                old = history[key, version]
                require(all(result[k] == old[k] for k in ("version_key", "public", "hidden")),
                        f"{key} {version} 历史版本或验收不一致")
            elif version == "original":
                require(failed, f"{key} 原始版本未复现")
            else:
                require(not failed and result["hidden"], f"{key} 参考版本仍有失败")


async def discover(folder: Path, row: dict, changed: list[str], items: list[dict]) -> list[str]:
    """用参考实现的真实整目录 JUnit 冻结完整集合，不把当前候选的收集结果当预期值。"""
    nodes = {test for item in items for test in item["tests"]}
    with SandboxWorkspace(folder, mode="docker") as box:
        snapshot = TestIntegritySnapshot.capture(box)
        unpack(row["repo"], row["commit"], box.root, *changed)
        require(not snapshot.detect_tampering(box), f"{row['id']} 预检改变了测试")
        with tempfile.TemporaryDirectory(dir=box.root) as temp:
            report = Path(temp) / "cases.xml"
            result = await box.run_pytest(
                ["-q", "--rootdir=.", "-o", "junit_family=legacy", "--tb=short",
                 "--junitxml=" + box.to_relative_posix(report), "requirements_public"],
                timeout_sec=90,
            )
            require(not result.timed_out and result.exit_code == 0,
                    f"{row['id']} 参考实例预检失败 {result.exit_code}\n{result.stdout[-2600:]}\n{result.stderr[-500:]}")
            cases = report_instances(report, nodes)
            require(cases and set(cases.values()) == {"passed"}, f"{row['id']} 参考实例不完整")
            require(not snapshot.detect_tampering(box), f"{row['id']} 收集期间改变了测试")
            return sorted(cases)


async def inspect_variant(folder: Path, row: dict, changed: list[str], mapping, variant: str,
                          patch: Path | None = None) -> dict:
    key = row["id"]
    with SandboxWorkspace(folder, mode="docker") as box:
        snapshot = TestIntegritySnapshot.capture(box)
        extra = {}
        if variant == "reference":
            unpack(row["repo"], row["commit"], box.root, *changed)
        elif patch is not None:
            paths = inspect_patch(box.root, patch, write=True)
            files = [(name, sha256((box.root / name).read_bytes()).hexdigest()) for name in sorted(paths)]
            extra["version_key"] = fingerprint([key, files])
            extra["patch_sha256"] = sha256(patch.read_bytes()).hexdigest()
        require(not snapshot.detect_tampering(box), f"{key} 替换实现时改变了测试")
        require(not (box.root / "hidden_tests").exists() and not (box.root / ".git").exists(), "隔离失败")
        box.freeze_baseline()
        public = await PytestCompletionVerifier(box, timeout_sec=90, snapshot=snapshot).verify()
        if variant == "original":
            require(public.reason == "pytest_failed" and "test_public.py::test_target" in public.output
                    and "1 failed, 1 passed" in public.output
                    and all(t not in public.output for t in ("ModuleNotFoundError", "ImportError:", "ERROR collecting")),
                    f"{key} 原始目标未按预期失败 {public.reason}\n{public.output[-1400:]}")
        else:
            require(public.passed and "2 passed" in public.output,
                    f"{key} {variant} 默认测试异常 {public.reason}\n{public.output[-1400:]}")
        evidence, ran = await verify_requirements(box, mapping, 0, 0, AutoApprovePolicy(), 90,
                                                  expected_digest=public.candidate_digest)
        require(ran and set(evidence) == {r.id for r in mapping}, f"{key} 未执行完整的公开映射")
        status = {k: e.status for k, e in evidence.items()}
        failed = set()
        for item in mapping:
            allowed = {"verified", "failed"} if item.tests else {"unverified"}
            proof = evidence[item.id]
            require(status[item.id] in allowed and public.candidate_digest == proof.candidate_digest,
                    f"{key} {variant} 缺少同一版本证据 {proof}")
            for check in proof.checks:
                require(check.reason in {"passed", "failed"} and
                        sorted(name for name, _ in check.observed) == list(check.expected),
                        f"{key} {variant} 有未执行的实例 {check}")
                for name, result in check.observed:
                    require(result in {"passed", "failed"}, f"{key} {name} 状态异常 {result}")
                    if result == "failed":
                        failed.add(name)
        if variant == "original":
            require("failed" in status.values(), f"{key} 逐项检测未能发现原始问题")
        if variant == "reference":
            require("failed" not in status.values(), f"{key} 参考修复仍有失败 {status}")
        # 所有公开检查完成后再交给独立终审。隐藏内容和测试输出不写入题面或公开证据。
        hidden, reason = await run_hidden_tests_holdout(folder, box.root, sandbox=box, timeout_sec=90)
        require(reason in {"public_and_hidden_passed", "hidden_tests_failed"},
                f"{key} {variant} 隐藏终审未正常执行 {reason}")
        require(variant != "reference" or hidden, f"{key} 参考修复未通过隐藏终审")
        print(key, variant, public.reason, status, "hidden", hidden, flush=True)
        return dict(public=public.passed, public_reason=public.reason, regression=True,
                    requirements=status, failed_instances=sorted(failed), hidden=hidden, **extra)


async def build_task(folder: Path, row: dict, history: bool) -> dict:
    key, number = row["id"], row["id"][-2:]
    check_origin(row)
    base, changed = implementation_changes(row)
    folder.mkdir()
    prepare(row, base, folder)
    (folder / "requirements_public").mkdir()
    for name, path in public_files(number).items():
        shutil.copyfile(path, folder / name)
    items = mapping_for(number)
    identities = await discover(folder, row, changed, items)
    mapping = bind_instances(items, identities)
    meta = folder / "task.json"
    data = json.loads(meta.read_text(encoding="utf8"))
    data["prompt"] += PROMPT_DETAILS.get(number, "")
    data["requirements"] = [item.model_dump(mode="json") for item in mapping]
    meta.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    task = BenchmarkTask.model_validate({**json.loads(meta.read_bytes()), "repo_path": folder})
    cfg = AgentConfig(closeout=CloseoutConfig(coverage=True))
    spec = build_trial_spec(config=cfg, task=task, run_id=key)
    require(spec.config.closeout.requirements == mapping, f"{key} 实际评测配置没有载入映射")
    result = dict(base=base, fix=row["commit"], changed=changed, checks=check_hashes(number, folder=folder),
                  prompt_sha256=sha256(task.prompt.encode()).hexdigest(), instances=identities)
    for variant in ("original", "reference"):
        result[variant] = await inspect_variant(folder, row, changed, mapping, variant)
    if history and number in HISTORY_TASKS:
        root, arms = HISTORY_TASKS[number]
        trials = [json.loads(line) for line in (root / "trials.jsonl").read_text(encoding="utf8").splitlines()]
        historical = {}
        for trial in trials:
            if trial["task_id"] != key or trial["variant"] not in arms:
                continue
            arm = trial["variant"]
            patch = root / "traces/patches" / (trial["run_id"] + ".patch")
            require(patch.resolve().parent == (root / "traces/patches").resolve() and arm not in historical,
                    "历史补丁路径异常或重复")
            check = await inspect_variant(folder, row, changed, mapping, arm, patch)
            require((check["public"], check["hidden"]) == (trial["public_passed"], trial["hidden_passed"]),
                    f"{key} {arm} 原归档与复算结果不符")
            historical[arm] = check
        require(set(historical) == arms, f"{key} 历史补丁不全")
        result["history"] = historical
    return result


async def build(out: Path, rows: list[dict], jobs: int, history: bool) -> None:
    out.mkdir(exist_ok=True, parents=True)
    suite = out / "suite"
    suite.mkdir()
    limit = asyncio.Semaphore(jobs)
    env = environment()
    print(out, env, flush=True)

    async def generate(row):
        async with limit:
            record = await build_task(suite / row["id"], row, history)
            write_json(out / (row["id"] + ".json"), record)
            return record

    results = await asyncio.gather(*(generate(row) for row in rows), return_exceptions=True)
    tasks = {}
    errors = []
    for row, result in zip(rows, results, strict=True):
        if isinstance(result, BaseException):
            print(row["id"], repr(result), flush=True)
            errors.append(result)
        else:
            tasks[row["id"]] = result
    if errors:
        raise errors[0]
    digest = hash_tree(suite)
    write_json(out / "suite.json", dict(version=VERSION, environment=env, sha256=digest,
                                       pytest_template_sha256=text_digest((DATA / "pytest.ini").read_bytes()),
                                       tasks=tasks))
    load_tasks(out, task_ids=tuple(tasks))
    if FROZEN.exists():
        frozen = json.loads(FROZEN.read_bytes())
        verify_report(frozen)
        for key, observed in tasks.items():
            expected = frozen["tasks"][key]
            if not history:
                expected.pop("history", None)
            require(expected == observed, f"{key} 本次实测与已冻结的公开检查不一致")
    print("Verified", len(tasks), "at", out, digest)


def record_suite(out: Path) -> None:
    """从完整验收批次提取可公开的数据，保留运行目录中的逐字节摘要。"""
    meta = json.loads((out / "suite.json").read_bytes())
    tasks = load_tasks(out, task_ids=tuple(meta["tasks"]))
    for key, task in tasks.items():
        result = meta["tasks"][key]
        require(result == json.loads((out / (key + ".json")).read_bytes()) and
                result["checks"] == check_hashes(key[-2:], folder=task.repo_path) and
                sha256(task.prompt.encode()).hexdigest() == result["prompt_sha256"] and
                task.requirements == bind_instances(mapping_for(key[-2:]), result["instances"]),
                f"{key} 运行目录与记录不符")
    report = dict(version=meta["version"], environment=meta["environment"],
                  pytest_template_sha256=meta["pytest_template_sha256"], tasks=meta["tasks"])
    verify_report(report)
    FROZEN.parent.mkdir(parents=True, exist_ok=True)
    write_json(FROZEN, report)
    print("Recorded", FROZEN)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="+", help="两位题号，默认全部 20 题")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--out", type=Path, help="新建的独立目录，须在仓库 .tmp_sandbox 或 runs 内")
    mode.add_argument("--check", action="store_true", help="仅离线核对 v2 公开记录，无需上游缓存与 Docker")
    mode.add_argument("--record", type=Path, help="从完整 --history 批次首次冻结 v2 记录，禁止覆盖")
    parser.add_argument("--jobs", type=int, choices=(1, 2), default=1)
    parser.add_argument("--history", action="store_true", help="加验本机留存的指定历史补丁")
    args = parser.parse_args()
    if (args.check or args.record) and (args.history or args.only):
        parser.error("核对或冻结完整记录时不能选择子集")
    if args.check:
        verify_report(json.loads(FROZEN.read_bytes()))
        print("Verified", VERSION, FROZEN)
        return
    OUT.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(OUT)
    os.environ.update(TEMP=str(OUT), TMP=str(OUT), TMPDIR=str(OUT))
    rows = json.loads((DATA / "manifest.json").read_text(encoding="utf8"))
    if args.only:
        rows = [r for r in rows if r["id"][-2:] in args.only]
        require(len(rows) == len(args.only), "未知或重复题号")
    requested = args.record or args.out
    out = requested.resolve() if requested else Path(tempfile.mkdtemp(dir=OUT, prefix="v2-"))
    if not any(out.is_relative_to(ROOT / root) for root in (".tmp_sandbox", "runs")):
        parser.error("输出须位于仓库 .tmp_sandbox 或 runs 内")
    if args.record:
        record_suite(out)
        return
    asyncio.run(build(out, rows, args.jobs, args.history))


if __name__ == "__main__":
    main()

"""从独立 Git 缓存构建盲测集，在固定的断网 Docker 环境验证原版与参考修复。"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import BenchmarkTask, build_trial_spec, load_benchmark_tasks
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import Candidate, freeze_candidate, is_test_rel_path, tree_hashes
from agent_harness.sandbox.patch import candidate_id, checked_path, manifest_digest
from agent_harness.tools.repository import RepositoryIndex
from scripts.blind_checks import (
    HIDDEN, IMAGE, SCOPES, check_nodes, proof, requirement_status, run_checks, verify_outcomes,
)
from scripts.blind_git import CACHE, ROOT, WORK, check_names, open_cache, source_files
from scripts.closeout_suite import bind_instances
from scripts.study_report import require, write_json

DATA = ROOT / "benchmarks_real/blind/v1"
CASES = DATA / "cases"
FROZEN = DATA / "verification.json"
VERSION = "blind-v1"
FROZEN_DIGEST = "950be499460beeb4ee30fde66136b36c91eeebedf05c62c6731e43135ee41d68"
ENVIRONMENT = dict(image_id=IMAGE, platform="linux/amd64", python="Python 3.11.16", pytest="pytest 8.3.4",
                   network="none")
NUMBERS = tuple(f"{n:02}" for n in range(1, 25))
TASKS = tuple("task_blind_" + n for n in NUMBERS)
FIELDS = {"id", "repo", "upstream", "base", "fix", "title", "prompt", "kind", "include", "changed",
          "requirements"}


def environment() -> None:
    help_text = (f"本套件需要 {ENVIRONMENT['platform']} 的 {IMAGE}。请先启动 Docker，"
                 "用 docker image load -i 载入受信任的原镜像归档。"
                 "仅核对已提交证据可用 --check，重建浮动标签不能代替原镜像。")
    try:
        inspected = subprocess.check_output(
            ["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", IMAGE],
            text=True, timeout=30,
        ).split()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("无法检查冻结镜像。" + help_text) from exc
    require(inspected == [IMAGE, ENVIRONMENT["platform"]], "镜像 ID 或平台不符。" + help_text)
    command = ["docker", "run", "--pull=never", "--rm", "--network", "none", "--read-only",
               "--tmpfs", "/teloop-pytest:rw,nosuid,size=64m", "-e", "TMPDIR=/teloop-pytest", IMAGE, "python"]
    for key, args in (("python", []), ("pytest", ["-m", "pytest"])):
        version = subprocess.check_output([*command, *args, "--version"], text=True, timeout=45)
        require(version.strip() == ENVIRONMENT[key], f"{key} 版本不一致。" + help_text)


def hashes(files: dict[str, bytes]) -> dict[str, str]:
    return {name: sha256(data).hexdigest() for name, data in files.items()}


def text(path: Path) -> bytes:
    require(path.is_file() and path.resolve() == path.absolute() and not path.is_symlink(), f"源文件异常 {path.name}")
    return path.read_bytes().replace(b"\r\n", b"\n")


def read_case(number: str) -> dict:
    require(number in NUMBERS, f"未知题号 {number!r}")
    folder = CASES / number
    case = json.loads(text(folder / "case.json"))
    key = "task_blind_" + number
    require(set(case) == FIELDS and case["id"] == key, f"{key} 字段或题号异常")
    repo = case["repo"]
    require(re.fullmatch("[a-z0-9][a-z0-9._-]*", repo)
            and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*", case["upstream"])
            and case["upstream"].split("/")[1].lower() == repo, f"{key} 上游不符")
    require(case["kind"] in {"behavior", "compatibility", "integration", "build"}
            and all(re.fullmatch("[0-9a-f]{40}", case[k]) for k in ("base", "fix"))
            and case["base"] != case["fix"], f"{key} 类别或来源不符")
    for field in ("include", "changed"):
        names = case[field]
        require(isinstance(names, list) and names and len(set(names)) == len(names), f"{key} {field} 无效")
        check_names(names)
    require(all(name.endswith(".py") for name in case["changed"]), "分层只计算运行时 Python 实现")
    items = case["requirements"]
    require(len(items) >= 2 and all(set(r) == {"id", "text", "tests"} and r["tests"] for r in items),
            f"{key} 至少两个可执行必验项")
    CloseoutConfig(coverage=True, requirements=items)
    return case


def checks(case: dict) -> tuple[dict[str, bytes], dict[str, list[str]]]:
    folder = CASES / case["id"][-2:]
    files = {path: text(folder / Path(path).name) for path in SCOPES.values()}
    expected = check_nodes(files, case["requirements"])
    mapping = bind_instances(case["requirements"], expected["requirements"])
    nested = any((path + "/").startswith("flit_core/flit_core/") for path in case["include"])
    pythonpath = "flit_core src ." if nested else "src ."
    ini = f"[pytest]\ntestpaths = acceptance\npythonpath = {pythonpath}\naddopts = -p no:cacheprovider\n"
    files["pytest.ini"] = ini.encode()
    meta = dict(task_id=case["id"], title=case["title"], prompt=case["prompt"],
                bug_type="maintenance", difficulty="medium",
                requirements=[r.model_dump(mode="json") for r in mapping])
    files["task.json"] = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode()
    hidden = {case["fix"][:10], case["base"][:10], case["upstream"], "hidden_tests", "test_hidden.py"}
    require(not any(token.encode() in data for token in hidden for name, data in files.items() if name != HIDDEN),
            f"{case['id']} 公开材料包含上游修复或终审标识")
    return files, expected


def verify_tree(folder: Path, expected: dict[str, str]) -> None:
    require(tree_hashes(folder, hidden=True) == expected, f"{folder.name} 装配字节或路径不符")
    dirs = {p for name in expected for p in Path(name).parents if p != Path(".")}
    require({p.relative_to(folder) for p in folder.rglob("*") if p.is_dir()} == dirs,
            f"{folder.name} 存在未登记子目录")


def assemble(folder: Path, files: dict[str, bytes]) -> None:
    require(folder.absolute() == folder.resolve(), "禁止将工作树写入重定向目录")
    check_names(files.keys() - set(SCOPES.values()) - {"pytest.ini", "task.json"})
    folder.mkdir()
    for name, content in files.items():
        dest = folder / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        with dest.open("xb") as handle:
            handle.write(content)
    verify_tree(folder, hashes(files))


def check_spec(folder: Path) -> None:
    task = BenchmarkTask.model_validate({**json.loads((folder / "task.json").read_bytes()), "repo_path": folder})
    for enabled in (False, True):
        cfg = AgentConfig(sandbox_mode="docker", docker_image=IMAGE, enable_memory=False, enable_lessons=False,
                          skills=False, match_skills=False, retrieval="graph", closeout=CloseoutConfig(coverage=enabled))
        spec = build_trial_spec(config=cfg, task=task, run_id=task.task_id)
        require(spec.task == task.prompt and spec.config.closeout.requirements == (task.requirements if enabled else ())
                and not spec.config.enable_memory and not spec.config.enable_lessons
                and not spec.config.skills and not spec.config.match_skills and not spec.use_mcp,
                "模型入口与盲测公开配置不一致")


def check_index(root: Path, case: dict, parent: dict[str, bytes]) -> None:
    index = RepositoryIndex(root)
    require(not index.cache, "不允许共享已预热的检索索引")
    paths, hints = index.describe(case["prompt"], "graph", 3)
    require(not index.limited and set(paths) <= index.docs.keys() == index.cache.keys() <= parent.keys(),
            "图检索覆盖不完整或使用了盲测范围外的材料")
    forbidden = (case["base"][:10], case["fix"][:10], "test_hidden.py", "hidden_tests/",
                 "verification.json", "reference.patch", "task_real_")
    require(not any(word in hints or any(word.encode() in data for data in parent.values())
                    for word in forbidden), "生产文件或检索提示暴露了评测材料")


def summary(cases: list[dict]) -> dict:
    old = json.loads((ROOT / "benchmarks_real/manifest.json").read_bytes())
    origins = {case["repo"] for case in cases}
    fixes = {case["fix"] for case in cases}
    require(origins.isdisjoint(row["repo"] for row in old) and fixes.isdisjoint(row["commit"] for row in old),
            "不得复用已调优仓库或修复")
    require(len(fixes) == len(cases), "同一上游修复不得复用")
    require(len({case["upstream"].casefold() for case in cases}) == len(origins), "上游缓存名冲突")
    cross = [case for case in cases if len(case["changed"]) > 1]
    three = sum(len(case["changed"]) >= 3 for case in cross)
    kinds = Counter(case["kind"] for case in cross)
    if len(cases) == len(NUMBERS):
        require(len(origins) >= 4 and len(cross) == 12 and three >= 6, "仓库数量或实现文件分层不符")
        require({"integration", "compatibility", "build"} <= set(kinds), "跨文件行为类别不全")
    return dict(total=len(cases), repositories=sorted(origins), single=len(cases) - len(cross),
                cross=len(cross), three_plus=three, cross_kinds=dict(sorted(kinds.items())),
                requirements=sum(len(case["requirements"]) for case in cases))


def _record(case: dict, production: dict, changed: dict, tests: dict, expected: dict) -> dict:
    return dict(source=f"https://github.com/{case['upstream']}/commit/{case['fix']}",
                case_sha256=sha256(text(CASES / case["id"][-2:] / "case.json")).hexdigest(),
                implementation_files=len(changed), checks=hashes(tests), production=production,
                changed=changed, hidden_digest=manifest_digest(hashes({"test_hidden.py": tests[HIDDEN]})),
                instances=expected)


def verify_record(case: dict, observed: dict) -> None:
    """只用本地测试、来源清单、生产字节摘要和逐实例结果重算候选及验收状态。"""
    key = case["id"]
    parent, changes = observed["production"], observed["changed"]
    check_names(parent.keys() | changes.keys())
    require(set(changes) == set(case["changed"]) and all(parent.get(n) != h for n, h in changes.items()),
            f"{key} 参考修复与来源清单不一致")
    require(all(re.fullmatch("[0-9a-f]{64}", h) for h in [*parent.values(), *changes.values()]),
            f"{key} 生产文件摘要无效")
    require(all(any(n == p or n.startswith(p + "/") for p in case["include"]) for n in parent.keys() | changes.keys())
            and all(any(n == p or n.startswith(p + "/") for n in parent) for p in case["include"]),
            f"{key} 生产导出范围不符")
    tests, expected = checks(case)
    record = _record(case, parent, changes, tests, expected)
    visible = parent | {n: h for n, h in record["checks"].items() if n != HIDDEN}
    baseline = manifest_digest(visible)
    for variant in ("original", "reference"):
        observed_checks = observed[variant]["checks"]
        verify_outcomes(observed_checks, expected, reference=variant == "reference")
        patch = changes if variant == "reference" else {}
        digest = manifest_digest({n: dict(before=parent.get(n), after=h) for n, h in patch.items()})
        record[variant] = dict(
            baseline_digest=baseline, tests_digest=manifest_digest({n: h for n, h in visible.items()
                                                                     if is_test_rel_path(n)}),
            environment_digest=manifest_digest({"mode": "docker", "image": IMAGE}), changes_digest=digest,
            candidate_digest=candidate_id(baseline, digest), checks=observed_checks,
            requirements=requirement_status(observed_checks, case["requirements"]),
        )
    require(record == observed, f"{key} 来源、验收规则、候选身份或逐项结果不一致")


def verify_report(report: dict, *, task_ids: tuple[str, ...] = TASKS) -> None:
    require(task_ids and tuple(sorted(set(task_ids))) == task_ids and set(task_ids) <= set(TASKS)
            and tuple(sorted(report["tasks"])) == task_ids, "盲测题号不完整、重复或未按顺序指定")
    cases = [read_case(key[-2:]) for key in task_ids]
    require(report == dict(version=VERSION, environment=ENVIRONMENT, summary=summary(cases), tasks=report["tasks"]),
            "套件版本、环境或分层不符")
    for case in cases:
        verify_record(case, report["tasks"][case["id"]])
    if task_ids == TASKS:
        require(manifest_digest(report) == FROZEN_DIGEST, "blind-v1 冻结摘要不符")


def frozen_report() -> dict:
    report = json.loads(text(FROZEN))
    verify_report(report)
    return report


def load_tasks(out: Path, *, task_ids: tuple[str, ...] = TASKS) -> dict[str, BenchmarkTask]:
    """装载完整复验目录或已选择的单题批次，逐文件对应冻结记录。"""
    report = json.loads(text(out / "suite.json"))
    verify_report(report, task_ids=tuple(task_ids))
    frozen = frozen_report()["tasks"]
    suite = out / "suite"
    require(suite.resolve() == suite.absolute() and sorted(p.name for p in suite.iterdir()) == sorted(task_ids),
            "实测目录被重定向或存在其他题目材料")
    for key, observed in report["tasks"].items():
        require(observed == frozen[key] == json.loads(text(out / (key + ".json"))),
                f"{key} 本次实测与冻结记录不一致")
        verify_tree(suite / key, observed["production"] | observed["checks"])
        check_spec(suite / key)
    tasks = {task.task_id: task for task in load_benchmark_tasks(suite)}
    require(tuple(tasks) == tuple(task_ids), "题目装载顺序错误")
    return tasks


async def recheck(task: BenchmarkTask, candidate: Candidate, *, timeout: float = 90) -> dict:
    """对相同冻结基线和镜像的任意终态候选重算三组证据，不使用在线通过标记。"""
    record = frozen_report()["tasks"][task.task_id]
    baseline = record["original"]
    require(not candidate.test_changes and all(getattr(candidate, k) == baseline[k] for k in (
        "baseline_digest", "tests_digest", "environment_digest")), "候选基线、原始验收或运行环境不符")
    results = await run_checks(candidate, record["instances"], hidden_root=task.repo_path / "hidden_tests",
                               hidden_digest=record["hidden_digest"], timeout=timeout)
    return proof(candidate, results, read_case(task.task_id[-2:])["requirements"])


async def build_case(case: dict, cache: Path, folder: Path, *, locked: dict, materialize_only: bool = False) -> dict:
    tests, expected = checks(case)
    parent, changes = source_files(case, cache)
    key = case["id"]
    record = _record(case, hashes(parent), hashes(changes), tests, expected)
    require(record == {k: v for k, v in locked.items() if k not in {"original", "reference"}},
            f"{key} 本地缓存或验收材料与冻结版本不符")
    files = parent | tests
    assemble(folder, files)
    check_spec(folder)
    visible = hashes({name: data for name, data in files.items() if name != HIDDEN})
    with SandboxWorkspace(folder, mode="docker", docker_image=IMAGE) as box:
        box.freeze_baseline()
        require(box.baseline.files == visible and not (box.root / "hidden_tests").exists(),
                f"{key} 模型可见文件不符")
        check_index(box.root, case, parent)
        if materialize_only:
            return record
        for variant in ("original", "reference"):
            if variant == "reference":
                for name, content in changes.items():
                    path = checked_path(box.root, name)
                    before = path.read_bytes() if path.exists() else None
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                    box.changes[name] = before, content
            candidate = freeze_candidate(box)
            results = await run_checks(candidate, expected, hidden_root=folder / "hidden_tests",
                                       hidden_digest=record["hidden_digest"])
            verify_outcomes(results, expected, reference=variant == "reference")
            record[variant] = proof(candidate, results, case["requirements"])
            print(key, variant, {scope: list(check.values()) for scope, check in results.items()}, flush=True)
    verify_tree(folder, hashes(files))
    return record


async def build(out: Path, numbers: list[str], *, jobs: int = 1, fetch: bool = False,
                cache: Path = CACHE, materialize_only: bool = False) -> None:
    out, cache = out.absolute(), cache.absolute()
    require(out.resolve() == out and out.is_relative_to(WORK) and cache.resolve() == cache
            and (not fetch or cache.is_relative_to(WORK))
            and not out.is_relative_to(cache) and not cache.is_relative_to(out),
            "输出须在 .tmp_sandbox/upgrade 下，外部缓存只读，不可重叠或重定向")
    require(numbers and len(numbers) == len(set(numbers)), "需要唯一题号")
    require(jobs in (1, 2), "并行度仅支持 1 或 2")
    frozen = frozen_report()["tasks"]
    cases = [read_case(n) for n in sorted(numbers)]
    counts = summary(cases)
    suite = out / "suite"
    out.mkdir(parents=True)
    suite.mkdir()
    os.environ.update(TEMP=str(out), TMP=str(out), TMPDIR=str(out))
    tempfile.tempdir = str(out)
    if not materialize_only:
        environment()
    caches = {name: open_cache(name, fetch=fetch, directory=cache) for name in sorted({c["upstream"] for c in cases})}
    gate = asyncio.Semaphore(jobs)

    async def one(case: dict) -> dict:
        async with gate:
            record = await build_case(case, caches[case["upstream"]], suite / case["id"],
                                      locked=frozen[case["id"]], materialize_only=materialize_only)
            write_json(out / (case["id"] + ".json"), record)
            return record

    results = await asyncio.gather(*(one(case) for case in cases), return_exceptions=True)
    tasks = {}
    errors = []
    for case, result in zip(cases, results, strict=True):
        if isinstance(result, BaseException):
            print(case["id"], result, flush=True)
            errors.append(result)
        else:
            tasks[case["id"]] = result
    if errors:
        raise errors[0]
    if materialize_only:
        print("仅装配", len(tasks), suite)
        return
    report = dict(version=VERSION, environment=ENVIRONMENT, summary=counts, tasks=tasks)
    verify_report(report, task_ids=tuple(tasks))
    write_json(out / "suite.json", report)
    load_tasks(out, task_ids=tuple(tasks))
    print("Verified", len(tasks), out, manifest_digest(report))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="+", choices=NUMBERS, default=NUMBERS)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="仓库 .tmp_sandbox/upgrade 下的新目录")
    mode.add_argument("--check", action="store_true", help="离线复算全量冻结归档，无需 Git 或 Docker")
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--jobs", type=int, choices=(1, 2), default=1)
    parser.add_argument("--materialize-only", action="store_true", help="仅装配，不运行测试和生成冻结结果")
    parser.add_argument("--fetch", action="store_true", help="显式允许从 GitHub 下载缺失的 bare 缓存")
    args = parser.parse_args()
    if args.check:
        if args.fetch or args.materialize_only or tuple(args.ids) != NUMBERS:
            parser.error("离线核对只能用于完整归档")
        report = frozen_report()
        print(VERSION, report["summary"], manifest_digest(report))
        return
    asyncio.run(build(args.output, list(args.ids), jobs=args.jobs, fetch=args.fetch, cache=args.cache,
                      materialize_only=args.materialize_only))


if __name__ == "__main__":
    main()

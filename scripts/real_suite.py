import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

from agent_harness.evals import load_benchmark_tasks
from agent_harness.evals.runner import TrialResult, run_hidden_tests_holdout
from agent_harness.loop import PytestCompletionVerifier
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.patch import inspect_patch

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "benchmarks_real"
CACHE = ROOT / "runs" / "real"
STRESS_EXCLUSION = "\n    -m 'not stress'\nmarkers =\n    stress: upstream stress tests\n"
REPOS = {
    "click": "pallets/click",
    "packaging": "pypa/packaging",
    "more-itertools": "more-itertools/more-itertools",
}
WHEELS = {
    "click": ("3.12.0", "e7a0304069ea895172e3c7bb703292e992c5d1555dd1233ab7b5621b5b69e62c"),
    "more-itertools": ("4.2.0", "2bee22dc8ba89c2e35b4e1ad575e596aac945c85672dd8f3cad21b629036e044"),
}


def git(repo: str, *args: str) -> bytes:
    bare = CACHE / "source" / (repo + ".git")
    if not bare.exists():
        subprocess.run(["git", "clone", "--bare", "https://github.com/" + REPOS[repo] + ".git",
                        str(bare)], check=True)
    return subprocess.check_output(["git", "--git-dir=" + str(bare), *args])


def unpack(repo: str, rev: str, dst: Path, *paths: str) -> None:
    data = git(repo, "archive", "--format=zip", rev, "--", *paths)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for item in archive.infolist():
            if not (dst / item.filename).resolve().is_relative_to(dst.resolve()):
                raise ValueError(item.filename)
        archive.extractall(dst)


def check_origin(row: dict) -> None:
    repo, fix, origin = row["repo"], row["commit"], row["origin"]
    proof = origin["evidence"]
    if not all(re.fullmatch("[a-f0-9]{40}", sha) for sha in (fix, proof)):
        raise ValueError(f"{row['id']} 需提供完整提交哈希")
    git(repo, "merge-base", "--is-ancestor", fix, proof)
    if not any(k in origin for k in ("pr", "issue")):
        raise ValueError(f"{row['id']} 缺少上游依据")
    if "issue_source" in origin and (origin["issue_source"] != "pr_body" or not origin.get("pr")
                                     or not isinstance(origin.get("issue"), int)):
        raise ValueError(f"{row['id']} 的 Issue 来源不明确")
    for kind, sha in (("pr", proof), ("issue", fix)):
        # PR 正文中才出现的 Issue 由来源表单独给出网页证据，Git 只核对 PR 号。
        if kind == "issue" and origin.get("issue_source") == "pr_body":
            continue
        if kind in origin:
            message = git(repo, "show", "-s", "--format=%B", sha).decode()
            if not re.search(rf"#{int(origin[kind])}\b", message):
                raise ValueError(f"{row['id']} 未找到上游关联 {kind}")


def backend(repo: str, destination: Path) -> None:
    version, expected = WHEELS[repo]
    directory = CACHE / "wheels"
    wheel = directory / f"flit_core-{version}-py3-none-any.whl"
    if not wheel.exists():
        subprocess.run([sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
                        "--no-cache-dir", "--only-binary=:all:", "--no-deps", "-d", str(directory),
                        "flit_core==" + version], check=True)
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != expected:
        raise ValueError(f"构建工具校验失败 {wheel.name}")
    destination.mkdir()
    shutil.copyfile(wheel, destination / wheel.name)


def task_prompt(row: dict) -> str:
    return row["prompt"] + " 请定位并修改实现，运行默认 pytest 验收，不得修改测试或验收配置。"


def prepare(row: dict, base: str, folder: Path) -> None:
    repo, key = row["repo"], row["id"]
    unpack(repo, base, folder)
    public = folder / "acceptance"
    hidden = folder / "hidden_tests"
    public.mkdir()
    hidden.mkdir()
    checks = DATA / "checks" / key[-2:]
    shutil.copyfile(checks / "test_public.py", public / "test_public.py")
    shutil.copyfile(checks / "test_hidden.py", hidden / "test_hidden.py")
    if row["kind"] == "build":
        backend(repo, public / "tests")
    for filename in ("pytest.ini", "task.json"):
        if (folder / filename).exists():
            raise ValueError(f"不能替换上游文件 {filename}")
    shutil.copyfile(DATA / "pytest.ini", folder / "pytest.ini")
    # 注入的验收配置优先于 pyproject，保留上游默认的压力测试排除项。
    project = folder / "pyproject.toml"
    if project.exists():
        with project.open("rb") as f:
            tool = tomllib.load(f).get("tool", {})
        options = tool.get("pytest", {}).get("ini_options", {})
        if options.get("addopts") == "-m 'not stress'":
            with (folder / "pytest.ini").open("a", encoding="utf8") as f:
                f.write(STRESS_EXCLUSION)
    meta = dict(task_id=key, title=row["title"], bug_type=row["kind"],
                difficulty="hard" if row["kind"] in ("refactor", "integration") else "medium",
                prompt=task_prompt(row))
    (folder / "task.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8")


def implementation_changes(row: dict) -> tuple[str, list[str]]:
    """比较第一父提交，仅选择本题允许替换的实现或发布配置。"""
    key, repo, fix = row["id"], row["repo"], row["commit"]
    base = git(repo, "rev-parse", "--verify", fix + "^1").decode().strip()
    paths = ["pyproject.toml"] if row["kind"] == "build" else [
        "more_itertools" if repo == "more-itertools" else "src"]
    changed = git(repo, "diff", "--name-only", base, fix, "--", *paths).decode().splitlines()
    if not changed:
        raise ValueError(f"{key} 没有实现变更")
    return base, changed


async def validate(row: dict, suite: Path, mode: str) -> dict:
    key, repo, fix = row["id"], row["repo"], row["commit"]
    base, changed = implementation_changes(row)
    folder = suite / key
    prepare(row, base, folder)
    # 只将上游实现变更放进第二份隔离副本，两个版本的测试、文档及任务描述完全一致。
    with SandboxWorkspace(folder, mode=mode) as broken:
        if (broken.root / "hidden_tests").exists() or (broken.root / ".git").exists():
            raise RuntimeError("隔离失败")
        red = await PytestCompletionVerifier(broken, timeout_sec=60).verify()
        if (red.exit_code != 1 or red.tampered_files or "1 failed, 1 passed" not in red.output
                or "test_public.py::test_target" not in red.output
                or any(e in red.output for e in ("ModuleNotFoundError", "ImportError:", "ERROR collecting"))):
            raise RuntimeError(f"{key} 基线未按预期失败\n{red.output[-1700:]}")
    with SandboxWorkspace(folder, mode=mode) as fixed:
        verifier = PytestCompletionVerifier(fixed, timeout_sec=60)
        unpack(repo, fix, fixed.root, *changed)
        green = await verifier.verify()
        if not green.passed or "2 passed" not in green.output:
            raise RuntimeError(f"{key} 参考修复未通过\n{green.output[-1700:]}")
        passed, reason = await run_hidden_tests_holdout(folder, fixed.root, sandbox=fixed, timeout_sec=60)
        if not passed:
            detail = await fixed.run_pytest(["-q", "hidden_tests"], timeout_sec=60)
            raise RuntimeError(f"{key} {reason}\n{detail.stdout[-1300:]}\n{detail.stderr[-400:]}")
    return dict(id=key, repo=REPOS[repo], base=base, fix=fix, changed=changed,
                baseline=red.output.split("short test summary info")[-1].splitlines()[-2:],
                regression="pass", target="fail_to_pass", holdout=reason, sandbox=mode)


async def replay(suite: Path, run: Path, *, legacy_patches: bool = False, timeout_sec: float = 60) -> None:
    """逐个隔离回放评测补丁，不调用模型，不写入原仓库或出题目录。"""
    tasks = {t.task_id: t.repo_path for t in load_benchmark_tasks(suite)}
    trials = [TrialResult.model_validate_json(s) for s in
              (run / "trials.jsonl").read_text(encoding="utf8").splitlines()]
    results = []
    for trial in trials:
        source = tasks[trial.task_id]
        if not trial.patch_path:
            if trial.patch_error or trial.passed:
                raise ValueError(f"{trial.run_id} 缺失补丁 {trial.patch_error}")
            print(trial.task_id, "无补丁，跳过")
            continue
        patch = (run / "traces" / "patches" / Path(trial.patch_path).name).resolve()
        if not patch.is_relative_to(run.resolve()):
            raise ValueError(patch)
        with SandboxWorkspace(source, mode="docker") as box:
            verifier = PytestCompletionVerifier(box, timeout_sec=timeout_sec)
            if Path(str(patch) + ".json").exists():
                inspect_patch(box.root, patch, write=True, expected_candidate_digest=trial.candidate_digest)
            else:
                # 兼容第一版历史试次。新批次必须有基线文件清单。
                if trial.candidate_digest or ((run / "study.json").exists() and not legacy_patches):
                    raise ValueError(f"{trial.run_id} 缺失补丁清单")
                env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(box.root.parent))
                for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
                    env.pop(name, None)
                subprocess.run(["git", "-c", "core.autocrlf=false", "apply", str(patch)],
                               cwd=box.root, env=env, check=True)
            public = await verifier.verify()
            hidden, reason = None, public.reason
            if public.passed:
                hidden, reason = await run_hidden_tests_holdout(
                    source, box.root, sandbox=box, timeout_sec=timeout_sec)
            same = (public.passed, hidden, reason) == (
                trial.public_passed, trial.hidden_passed, trial.verifier_reason)
            results.append(dict(run_id=trial.run_id, public=public.passed, hidden=hidden,
                                candidate_digest=trial.candidate_digest, reason=reason, same=same))
            print(trial.task_id, reason, "一致" if same else "不一致", flush=True)
            if hidden is False and reason != "hidden_tests_timeout":
                detail = await box.run_pytest(["-q", "--tb=short", "hidden_tests"], timeout_sec=timeout_sec)
                print(detail.stdout[-650:])
    if not results:
        raise ValueError("没有可回放补丁")
    with tempfile.NamedTemporaryFile(mode="w", prefix="replay-", suffix=".json", dir=run,
                                     encoding="utf8", delete=False) as out:
        json.dump(results, out, indent=2)
        print(out.name)
    if not all(row["same"] for row in results):
        raise RuntimeError("回放与原记录不同，请核对")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox", choices=["local", "docker"], required=True)
    parser.add_argument("--only", nargs="+", help="例如 01 06 15，省略则校验全部")
    parser.add_argument("--sources-only", action="store_true", help="仅核验提交关系与 Issue / PR 编号")
    parser.add_argument("--click-smoke", type=Path, help="复查 Click 上游流生命周期测试的默认选取与耗时")
    parser.add_argument("--replay", nargs=2, type=Path, metavar=("SUITE", "EVAL"),
                        help="用 Docker 在全新副本复验该批次导出的补丁")
    parser.add_argument("--replay-study", type=Path, nargs="+", help="从 study.json 读取对应的出题目录并回放")
    parser.add_argument("--replay-timeout", type=int, choices=range(1, 301), metavar="SECONDS", default=60,
                        help="为未保存测试超时设置的批次指定原始验收时限")
    parser.add_argument("--legacy-patches", action="store_true", help="允许在全新沙盒回放没有校验清单的历史批次")
    args = parser.parse_args()
    os.chdir(ROOT)
    temp = ROOT / ".tmp_sandbox" / "work"
    temp.mkdir(exist_ok=True, parents=True)
    tempfile.tempdir = os.environ["TEMP"] = os.environ["TMP"] = str(temp)
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    if args.click_smoke:
        fixture = args.click_smoke / "task_real_04"
        if args.sandbox != "docker" or not fixture.resolve().is_relative_to(CACHE.resolve()):
            parser.error("请提供本项目的真实仓库 suite 并使用 Docker")
        with SandboxWorkspace(fixture, mode="docker") as box:
            result = await box.run_pytest(["-q", "tests/test_stream_lifecycle.py"], timeout_sec=40)
            print(result.stdout[-750:], result.stderr[-350:])
            if result.exit_code != 0 or "deselected" not in result.stdout:
                raise RuntimeError("上游常规测试失败或未排除压力测试")
        return
    if args.replay_study:
        if args.sandbox != "docker" or args.only or args.replay or args.sources_only:
            parser.error("批量回放只能搭配 --sandbox docker")
        for run in args.replay_study:
            if not run.resolve().is_relative_to((ROOT / "runs").resolve()):
                parser.error("批次须位于 runs 内")
            study = json.loads((run / "study.json").read_text(encoding="utf8"))
            suite = run / "fixture" if study["study"] in {"skills", "skill_selection"} else Path(study["suite"])
            if not suite.resolve().is_relative_to(ROOT):
                parser.error("出题目录须位于项目内")
            await replay(suite, run, legacy_patches=args.legacy_patches,
                         timeout_sec=study["config"].get("tool_timeout_sec", args.replay_timeout))
        return
    if args.replay:
        if args.sandbox != "docker" or args.only:
            parser.error("回放使用 --sandbox docker，不能同时选择 --only")
        await replay(*args.replay, legacy_patches=args.legacy_patches)
        return
    rows = json.loads((DATA / "manifest.json").read_text(encoding="utf8"))
    if args.only:
        rows = [r for r in rows if r["id"][-2:] in args.only]
        if len(rows) != len(set(args.only)):
            parser.error("未知题号")
    CACHE.mkdir(exist_ok=True, parents=True)
    for row in rows:
        check_origin(row)
    print(f"已核对 {len(rows)} 道任务的上游提交与提交消息中的 Issue 或 PR 编号", flush=True)
    if args.sources_only:
        return
    batch = Path(tempfile.mkdtemp(prefix="validated-", dir=CACHE))
    suite = batch / "suite"
    suite.mkdir()
    print(batch, flush=True)
    with (batch / "verification.jsonl").open("x", encoding="utf8") as out:
        for row in rows:
            result = await validate(row, suite, args.sandbox)
            out.write(json.dumps(result, ensure_ascii=False) + "\n")
            out.flush()
            print(row["id"], row["title"], "基线目标失败、回归通过；参考实现双测通过", flush=True)
    tasks = load_benchmark_tasks(suite)
    if len(tasks) != len(rows):
        raise RuntimeError("任务数不一致")
    print(f"已验证 {len(tasks)} 道，eval --benchmarks {suite.relative_to(ROOT)}")


if __name__ == "__main__":
    asyncio.run(main())

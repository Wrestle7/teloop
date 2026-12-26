"""只使用本地上游镜像和断网 Docker，在模型请求前验证公开检测能力。"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
import json
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import shutil
from tempfile import TemporaryDirectory

from agent_harness.closeout import CloseoutConfig
from agent_harness.evals.runner import load_benchmark_tasks, run_hidden_tests_holdout
from agent_harness.loop.coverage import verify_requirements
from agent_harness.loop.verifier import PytestCompletionVerifier
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.tools import AutoApprovePolicy
from scripts.real_suite import CACHE, DATA, implementation_changes, prepare, unpack
from scripts.study_report import require, write_json

OUT = Path("runs/closeout-1215")
TASKS = ("task_real_01", "task_real_06", "task_real_11")
PUBLIC = DATA / "closeout"
FROZEN = PUBLIC / "v2/verification.json"


def bind_instances(items: list[dict], identities: list[str]) -> tuple:
    """只为当前清单引用的函数绑定参考实现中实际运行的实例。"""
    normalized = []
    for item in items:
        nodes = set(item["tests"])
        selected = sorted(name for name in identities if name.partition("[")[0] in nodes)
        require({name.partition("[")[0] for name in selected} == nodes, "未冻结完整的需求测试")
        normalized.append(dict(item, instances=selected))
    return CloseoutConfig(coverage=True, requirements=normalized).requirements


def legacy_mapping(key: str, folder: Path, items: list[dict]) -> tuple:
    """旧题文件及哈希保持原样。只对已核实脚本装入冻结的参数实例。"""
    record = json.loads(FROZEN.read_text(encoding="utf8"))["tasks"][key]
    source = folder / "requirements_public/test_requirements.py"
    digest = sha256(source.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    checks = record["checks"]
    require(checks.get("legacy/test_requirements.py", checks["requirements_public/test_requirements.py"]) == digest,
            "旧题公开测试已改变")
    return bind_instances(items, record["instances"])


def _tree_hashes(root: Path) -> tuple[str, str]:
    """新归档固定按 POSIX 路径组件排序。旧 Windows 顺序复用同一批文件摘要。"""
    files = {path.relative_to(root).as_posix(): sha256(path.read_bytes()).digest()
             for path in root.rglob("*") if path.is_file()}

    def ordered_digest(order: type[PurePath]) -> str:
        digest = sha256()
        for name in sorted(files, key=lambda n: (order(n), n)):
            digest.update(name.encode("utf8") + b"\0")
            digest.update(files[name])
        return digest.hexdigest()

    return ordered_digest(PurePosixPath), ordered_digest(PureWindowsPath)


def hash_tree(root: Path) -> str:
    return _tree_hashes(root)[0]


def verify_tree(root: Path, expected: str) -> None:
    require(expected in _tree_hashes(root), "验收集已改变")


def load_tasks(out: Path = OUT, *, task_ids=TASKS):
    meta = json.loads((out / "suite.json").read_text(encoding="utf8"))
    suite = out / "suite"
    verify_tree(suite, meta["sha256"])
    tasks = {task.task_id: task for task in load_benchmark_tasks(suite)}
    require(tuple(tasks) == tuple(task_ids), "实验题目不完整")
    if not meta.get("version"):
        for key, task in tasks.items():
            items = [item.model_dump(mode="json") for item in task.requirements]
            mapping = legacy_mapping(key, task.repo_path, items)
            tasks[key] = task.model_copy(update={"requirements": mapping})
    return tasks


async def check_variant(folder, mapping, row, changed, *, fixed):
    with SandboxWorkspace(folder, mode="docker") as box:
        require(not (box.root / "hidden_tests").exists() and not (box.root / ".git").exists(),
                "沙盒不应包含终审或上游提交")
        verifier = PytestCompletionVerifier(box, timeout_sec=60)
        if fixed:
            unpack(row["repo"], row["commit"], box.root, *changed)
        public = await verifier.verify()
        require(public.exit_code == (0 if fixed else 1) and not public.tampered_files
                and ("2 passed" if fixed else "1 failed, 1 passed") in public.output,
                f"{row['id']} 默认测试结果异常 {public.output[-400:]}")
        evidence, ran = await verify_requirements(box, mapping, int(fixed), 0, AutoApprovePolicy(), 60)
        status = {key: ev.status for key, ev in evidence.items()}
        checked = [e for e in evidence.values() if e.tests]
        print(row["id"], "reference" if fixed else "original", status, flush=True)
        if fixed and any(e.status != "verified" for e in checked):
            details = await box.run_pytest(["-q", "--tb=short", "requirements_public"], timeout_sec=60)
            raise ValueError(f"{row['id']} 参考版本未通过逐项检查\n{details.stdout[-1400:]}")
        require(ran and all(ev.status in {"verified", "failed"} for ev in checked),
                f"未获取可执行证据 {evidence}")
        require(all(ev.status == "verified" for ev in checked) == fixed, "公开检查不能区分上游两版")
        require(not verifier.snapshot.detect_tampering(box), "测试文件已改变")
        hidden = None
        if fixed:
            hidden, _ = await run_hidden_tests_holdout(folder, box.root, sandbox=box, timeout_sec=60)
            require(hidden, "上游修复未通过独立终审")
        return dict(public=public.passed, requirements=status, hidden=hidden)


async def prepare_suite(out: Path = OUT, *, task_ids=TASKS):
    rows = json.loads((DATA / "manifest.json").read_text(encoding="utf8"))
    require(tuple(task_ids) == tuple(sorted(set(task_ids))) and task_ids
            and set(task_ids) <= {r["id"] for r in rows}, "题号需要唯一、有序并来自真实仓库清单")
    out.mkdir(parents=True, exist_ok=True)
    seeds = {}
    with TemporaryDirectory(dir=out, prefix="preflight-") as work:
        suite = Path(work)
        for key in task_ids:
            row = next(r for r in rows if r["id"] == key)
            repo, fix = row["repo"], row["commit"]
            require((CACHE / "source" / (repo + ".git")).is_dir(), f"请先准备本地上游镜像 {repo}")
            base, changed = implementation_changes(row)
            folder = suite / key
            folder.mkdir()
            prepare(row, base, folder)
            overlay = PUBLIC / key[-2:]
            target = folder / "requirements_public"
            target.mkdir()
            shutil.copyfile(overlay / "test_requirements.py", target / "test_requirements.py")
            if row["kind"] == "build":
                shutil.copyfile(PUBLIC / "build_sdist.py", target / "conftest.py")
            items = json.loads((overlay / "requirements.json").read_text(encoding="utf8"))
            mapping = legacy_mapping(key, folder, items)
            # 所有组看到完全相同的文件，只有开启覆盖策略的组会自动展示和执行映射。
            meta_path = folder / "task.json"
            meta = json.loads(meta_path.read_text(encoding="utf8"))
            meta["requirements"] = items
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf8")
            checks = {}
            for fixed in (False, True):
                checks["reference" if fixed else "original"] = await check_variant(
                    folder, mapping, row, changed, fixed=fixed)
            seeds[key] = dict(base=base, fix=fix, **checks)
        canonical, windows = _tree_hashes(suite)
        if not (out / "suite").exists():
            shutil.copytree(suite, out / "suite")
        require(hash_tree(out / "suite") == canonical, "现有任务与新任务不一致，拒绝覆盖")
        record = out / "suite.json"
        if not record.exists():
            write_json(record, dict(sha256=canonical, tasks=seeds))
        result = json.loads(record.read_bytes())
        require(result in (dict(sha256=canonical, tasks=seeds), dict(sha256=windows, tasks=seeds)),
                "已有校验记录不一致")
    load_tasks(out, task_ids=task_ids)
    print("Verified", result["sha256"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--only", nargs="+", help="按升序提供带逐项检查的两位题号")
    args = parser.parse_args()
    selected = tuple(f"task_real_{n}" for n in args.only) if args.only else TASKS
    asyncio.run(prepare_suite(args.out, task_ids=selected))

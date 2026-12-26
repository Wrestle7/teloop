import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath


Changes = dict[str, tuple[bytes | None, bytes]]
PRIVATE_NAMES = frozenset({".git", ".env", ".private", "hidden_tests", ".tmp_sandbox"})
PRIVATE_ROOTS = frozenset({"runs", "traces", ".agent_harness"})


def private_component(name: str, *, root: bool) -> bool:
    name = name.lower()
    return (name in PRIVATE_NAMES or (name.startswith(".env.") and name != ".env.example")
            or (root and name in PRIVATE_ROOTS))


def checked_path(root: Path, rel: str) -> Path:
    parts = PurePosixPath(rel).parts
    if (not parts or rel != "/".join(parts) or "\\" in rel or ":" in rel
            or any(p in {"..", "."} or private_component(p, root=i == 0)
                   or p.rstrip(" .") != p for i, p in enumerate(parts))):
        raise ValueError(f"不可交付的路径 {rel!r}")
    target = root.joinpath(*parts)
    if target.resolve() != target or not target.is_relative_to(root):
        raise ValueError(f"拒绝链接或越界路径 {rel!r}")
    return target


def _git_env(root: Path) -> dict[str, str]:
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(root))
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    return env


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def change_hashes(changes: Changes) -> dict[str, dict[str, str | None]]:
    return {
        name: {"before": _digest(before), "after": _digest(after)}
        for name, (before, after) in changes.items() if before != after
    }


def manifest_digest(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def candidate_id(baseline_digest: str, changes_digest: str) -> str:
    return manifest_digest({"baseline": baseline_digest, "changes": changes_digest})


def inspect_patch(repo: Path, patch: Path, *, write: bool = False,
                  expected_candidate_digest: str | None = None) -> list[str]:
    """只接受本工具生成的补丁，对整组文件先校验基线，再显式应用。"""
    root = repo.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("目标必须是仓库目录")
    data = patch.read_bytes()
    meta = json.loads(Path(str(patch) + ".json").read_text(encoding="utf8"))
    if not isinstance(meta, dict) or meta.get("version") != 1 or meta.get("sha256") != _digest(data):
        raise ValueError("补丁和交付清单不匹配")
    files = meta.get("files")
    if not isinstance(files, dict) or not files:
        raise ValueError("缺少补丁文件清单")
    if {"baseline_digest", "changes_digest", "candidate_digest"}.intersection(meta):
        baseline = meta.get("baseline_digest")
        if not isinstance(baseline, str) or not re.fullmatch("[0-9a-f]{64}", baseline):
            raise ValueError("候选基线摘要无效")
        net = manifest_digest(files)
        if meta.get("changes_digest") != net or meta.get("candidate_digest") != candidate_id(baseline, net):
            raise ValueError("候选摘要与补丁变更清单不一致")
    if expected_candidate_digest is not None:
        from agent_harness.sandbox.candidate import tree_hashes

        if meta.get("candidate_digest") != expected_candidate_digest:
            raise ValueError("评测记录与补丁候选摘要不一致")
        if manifest_digest(tree_hashes(root, source=True)) != meta["baseline_digest"]:
            raise ValueError("回放仓库与候选基线不一致")
    for rel, item in files.items():
        if (not isinstance(item, dict) or set(item) != {"before", "after"}
                or not re.fullmatch("[0-9a-f]{64}", str(item["after"]))):
            raise ValueError(f"文件清单格式无效 {rel}")
        target = checked_path(root, rel)
        if _digest(target.read_bytes() if target.exists() else None) != item["before"]:
            raise ValueError(f"目标文件与运行前基线不一致，请先核对 {rel}")

    def apply(*args: str, folder: Path = root) -> bytes:
        result = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", *args, "-"],
                                cwd=folder, env=_git_env(folder.parent), input=data,
                                capture_output=True, timeout=20)
        if result.returncode:
            raise ValueError(result.stderr.decode(errors="replace")[:500])
        return result.stdout
    paths = [line.split(b"\t", 2)[2].decode("utf8")
             for line in apply("--numstat", "-z").split(b"\x00") if line]
    if not paths or sorted(paths) != sorted(files):
        raise ValueError("变更文件与清单不匹配")
    apply("--check")
    # 先在仅含目标文件的副本中核验应用后字节，避免清单损坏时向用户工作区写入。
    with tempfile.TemporaryDirectory(prefix="agent-preview-") as tmp:
        preview = Path(tmp).resolve()
        for rel, item in files.items():
            if item["before"] is not None:
                target = checked_path(preview, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(checked_path(root, rel).read_bytes())
        apply(folder=preview)
        for rel, item in files.items():
            if _digest(checked_path(preview, rel).read_bytes()) != item["after"]:
                raise ValueError(f"补丁预演与交付清单不符 {rel}")
    if write:
        for rel, item in files.items():
            target = checked_path(root, rel)
            if _digest(target.read_bytes() if target.exists() else None) != item["before"]:
                raise ValueError(f"预演期间基线发生变化 {rel}")
        apply()
        for rel, item in files.items():
            if _digest(checked_path(root, rel).read_bytes()) != item["after"]:
                raise ValueError(f"应用后文件内容与交付清单不符 {rel}")
    return paths


def export_patch(changes: Changes, dest: Path, *, baseline_digest: str | None = None) -> Path | None:
    """以本次运行首次编辑前的字节为基准，只导出工具实际修改的文件。"""
    changes = {rel: pair for rel, pair in changes.items() if pair[0] != pair[1]}
    if not changes:
        return None
    with tempfile.TemporaryDirectory(prefix="agent-patch-") as tmp:
        root = Path(tmp).resolve()
        old, new = root / "a", root / "b"
        old.mkdir()
        new.mkdir()
        for rel, (before, after) in changes.items():
            for folder, data in ((old, before), (new, after)):
                path = checked_path(folder, rel)
                if data is None:
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        # 不读取上层工作区的索引，保留源文件原有换行。
        env = _git_env(root)
        git = ["git", "-c", "core.autocrlf=false"]
        diff = subprocess.run([*git, "diff", "--no-index", "--no-prefix", "--binary",
                               "--no-renames", "--no-ext-diff", "--no-textconv", "--", "a", "b"],
                              cwd=root, env=env, capture_output=True, timeout=20)
        if diff.returncode == 0:
            return None
        if diff.returncode != 1 or not diff.stdout:
            raise RuntimeError(diff.stderr.decode(errors="replace"))
        subprocess.run([*git, "apply", "--check", "-"], input=diff.stdout, cwd=old,
                       env=env, check=True, capture_output=True, timeout=20)
        dest.parent.mkdir(parents=True, exist_ok=True)
        files = change_hashes(changes)
        manifest = {"version": 1, "sha256": _digest(diff.stdout), "files": files}
        if baseline_digest is not None:
            if not re.fullmatch("[0-9a-f]{64}", baseline_digest):
                raise ValueError("候选基线摘要无效")
            net = manifest_digest(files)
            manifest.update(baseline_digest=baseline_digest, changes_digest=net,
                            candidate_digest=candidate_id(baseline_digest, net))
        sidecar = Path(str(dest) + ".json")
        with sidecar.open("x", encoding="utf8") as info:
            try:
                with dest.open("xb") as f:
                    f.write(diff.stdout)
                json.dump(manifest, info, indent=2)
            except BaseException:
                info.close()
                sidecar.unlink(missing_ok=True)
                raise
        return dest

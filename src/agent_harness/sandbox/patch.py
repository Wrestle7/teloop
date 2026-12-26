from __future__ import annotations

from base64 import b64decode, b64encode
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from agent_harness.closeout import CloseoutState
    from agent_harness.sandbox.candidate import Candidate


Changes = dict[str, tuple[bytes | None, bytes]]
PRIVATE_NAMES = frozenset({".git", ".env", ".private", "hidden_tests", ".tmp_sandbox"})
PRIVATE_ROOTS = frozenset({"runs", "traces", ".agent_harness"})
_PERSISTENT_ROOTS = frozenset({"runs", ".agent_harness", ".private"})


def private_storage_path(path: Path, repo: Path) -> bool:
    """传入已解析的宿主路径。仓库内持久化位置仅限工作副本会排除的专用目录。"""
    if repo.is_relative_to(path):
        return False
    return not path.is_relative_to(repo) or path.relative_to(repo).parts[0] in _PERSISTENT_ROOTS


def private_component(name: str, *, root: bool) -> bool:
    name = name.lower()
    return (name in PRIVATE_NAMES or (name.startswith(".env.") and name != ".env.example")
            or (root and name in PRIVATE_ROOTS))


def _parts(rel: str) -> tuple[str, ...]:
    parts = PurePosixPath(rel).parts
    if (not parts or rel.startswith("/") or rel != "/".join(parts) or "\\" in rel or ":" in rel or "\x00" in rel
            or any(p in {"..", "."} or private_component(p, root=i == 0)
                   or p.rstrip(" .") != p for i, p in enumerate(parts))):
        raise ValueError(f"不可交付的路径 {rel!r}")
    return parts


def checked_path(root: Path, rel: str) -> Path:
    target = root.joinpath(*_parts(rel))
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


Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class FrozenFile(BaseModel):
    """私有检查点保存原始字节。before 为空值表示新建，空串表示原文件长度为零。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    before: str | None = Field(repr=False)
    after: str = Field(repr=False)
    before_sha256: Digest | None
    after_sha256: Digest

    def decode(self) -> tuple[bytes | None, bytes]:
        before = b64decode(self.before, validate=True) if self.before is not None else None
        after = b64decode(self.after, validate=True)
        if before == after or _digest(before) != self.before_sha256 or _digest(after) != self.after_sha256:
            raise ValueError("冻结文件内容与交付摘要不一致")
        return before, after


class FrozenDelivery(BaseModel):
    """可独立重建的私有终态。公开补丁清单仅含路径和摘要。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    run_id: str = Field(min_length=1)
    stop_reason: str = Field(min_length=1)
    baseline_digest: Digest
    changes_digest: Digest
    candidate_digest: Digest
    tests_digest: Digest
    environment_digest: Digest
    files: dict[str, FrozenFile] = Field(repr=False)
    revision: int = Field(ge=0)
    public: bool | None
    verification_reason: str
    requirements: dict[str, str]

    @property
    def digest(self) -> str:
        return manifest_digest(self.model_dump(mode="json"))

    def changes(self) -> Changes:
        result = {}
        for rel, content in self.files.items():
            _parts(rel)
            result[rel] = content.decode()
        net = manifest_digest(change_hashes(result))
        if net != self.changes_digest or self.candidate_digest != candidate_id(self.baseline_digest, net):
            raise ValueError("冻结交付与候选摘要不一致")
        return result

    @model_validator(mode="after")
    def _validate_candidate(self) -> FrozenDelivery:
        self.changes()
        return self


def freeze_delivery(candidate: Candidate, *, run_id: str, stop_reason: str,
                    closeout: CloseoutState | None) -> FrozenDelivery:
    if closeout and closeout.candidate_digest and closeout.candidate_digest != candidate.digest:
        raise ValueError("验收结果与交付候选不一致")
    files = {
        name: FrozenFile(before=b64encode(before).decode("ascii") if before is not None else None,
                         after=b64encode(after).decode("ascii"),
                         before_sha256=_digest(before), after_sha256=_digest(after))
        for name, (before, after) in sorted(candidate.changes.items()) if before != after
    }
    return FrozenDelivery(
        run_id=run_id, stop_reason=stop_reason, files=files, candidate_digest=candidate.digest,
        baseline_digest=candidate.baseline_digest, changes_digest=candidate.changes_digest,
        tests_digest=candidate.tests_digest, environment_digest=candidate.environment_digest,
        revision=closeout.revision if closeout else 0, public=closeout.final_public if closeout else None,
        verification_reason=(closeout.final_reason or "") if closeout else "",
        requirements={k: v.status for k, v in closeout.evidence.items()} if closeout else {},
    )


def read_patch(patch: Path) -> tuple[bytes, dict]:
    sidecar = Path(str(patch) + ".json")
    if any(p.is_symlink() or not p.is_file() for p in (patch, sidecar)):
        raise ValueError("补丁或交付清单缺失，或指向链接")
    data = patch.read_bytes()
    meta = json.loads(sidecar.read_bytes())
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
    if len({os.path.normcase(rel) for rel in files}) != len(files):
        raise ValueError("交付清单包含同名目标")
    for rel, item in files.items():
        _parts(rel)
        if (not isinstance(item, dict) or set(item) != {"before", "after"}
                or item["before"] == item["after"]
                or (item["before"] is not None and not re.fullmatch("[0-9a-f]{64}", str(item["before"])))
                or not re.fullmatch("[0-9a-f]{64}", str(item["after"]))):
            raise ValueError(f"文件清单格式无效 {rel}")
    return data, meta


def _read_target(root: Path, rel: str) -> bytes | None:
    target = checked_path(root, rel)
    if target.exists() and not target.is_file():
        raise ValueError(f"目标不是普通文件 {rel}")
    return target.read_bytes() if target.exists() else None


def _preview(data: bytes, files: dict, target: dict[str, bytes | None], *, reverse: bool = False,
             directory: Path | None = None) -> Changes:
    """Git 只在独立目录执行。恢复时还原写前字节，避免单凭清单宣称已经写入。"""
    def apply(*args: str) -> bytes:
        result = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", *args, "-"],
                                cwd=preview, env=_git_env(preview.parent), input=data,
                                capture_output=True, timeout=20)
        if result.returncode:
            raise ValueError(result.stderr.decode(errors="replace")[:500])
        return result.stdout

    with tempfile.TemporaryDirectory(prefix="agent-preview-", dir=directory) as tmp:
        preview = Path(tmp).resolve()
        paths = [line.split(b"\t", 2)[2].decode("utf8")
                 for line in apply("--numstat", "-z").split(b"\x00") if line]
        if sorted(paths) != sorted(files):
            raise ValueError("变更文件与清单不匹配")
        for rel, content in target.items():
            if content is not None:
                path = checked_path(preview, rel)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        apply(*(["--reverse"] if reverse else []))
        result = {}
        for rel in paths:
            current = _read_target(preview, rel)
            before, after = (current, target[rel]) if reverse else (target[rel], current)
            if after is None or files[rel] != {"before": _digest(before), "after": _digest(after)}:
                raise ValueError(f"补丁预演与交付清单不符 {rel}")
            result[rel] = (before, after)
        return result


def _write_target(root: Path, rel: str, before: bytes | None, after: bytes) -> None:
    target = checked_path(root, rel)
    target.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".teloop-write-", delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(after)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            if before is not None:
                shutil.copymode(target, temp)
            if _read_target(root, rel) != before:
                raise ValueError(f"预演期间基线发生变化 {rel}")
            if before is None:
                os.link(temp, target)
            else:
                os.replace(temp, target)
        finally:
            handle.close()
            temp.unlink(missing_ok=True)


@contextmanager
def repository_lock(repo: Path) -> Iterator[None]:
    """同机写回互斥，不依赖各进程的临时目录，也不在用户仓库内落锁文件。"""
    root = repo.resolve(strict=True)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.ReleaseMutex.argtypes = kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        key = manifest_digest({"repo": os.path.normcase(str(root))})
        mutex = kernel.CreateMutexW(None, False, "Global\\teloop-apply-" + key)
        if not mutex:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            result = kernel.WaitForSingleObject(mutex, 30_000)
            if result == 0x102:
                raise TimeoutError("等待仓库写回锁超时")
            # WAIT_ABANDONED 同样获得锁。上个持有者异常终止后须重新逐文件核对。
            if result not in (0, 0x80):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                yield
            finally:
                kernel.ReleaseMutex(mutex)
        finally:
            kernel.CloseHandle(mutex)
    else:
        import fcntl

        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("等待仓库写回锁超时") from None
                    time.sleep(0.05)
            yield
        finally:
            os.close(fd)


@dataclass(frozen=True, slots=True)
class PatchReview:
    status: Literal["before", "after", "mixed", "drift"]
    paths: tuple[str, ...]
    before: tuple[str, ...]
    after: tuple[str, ...]
    conflicts: tuple[str, ...]
    written: bool = False


def reconcile_patch(repo: Path, patch: Path, *, write: bool = False,
                    expected_candidate_digest: str | None = None,
                    before_write: Callable[[], None] | None = None) -> PatchReview:
    """只有所有目标都在写前状态且显式授权，才写回已经逐字节验证的结果。"""
    root = repo.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("目标必须是仓库目录")
    with repository_lock(root):
        data, meta = read_patch(patch)
        if expected_candidate_digest is not None:
            from agent_harness.sandbox.candidate import tree_hashes

            if meta.get("candidate_digest") != expected_candidate_digest:
                raise ValueError("评测记录与补丁候选摘要不一致")
            if manifest_digest(tree_hashes(root, source=True)) != meta["baseline_digest"]:
                raise ValueError("回放仓库与候选基线不一致")
        files = meta["files"]
        target = {rel: _read_target(root, rel) for rel in files}
        before, after, conflicts = [], [], []
        for rel, item in files.items():
            value = _digest(target[rel])
            if value == item["before"]:
                before.append(rel)
            elif value == item["after"]:
                after.append(rel)
            else:
                conflicts.append(rel)
        if conflicts or (before and after):
            return PatchReview("drift" if conflicts else "mixed", tuple(files), tuple(before),
                               tuple(after), tuple(conflicts))
        changes = _preview(data, files, target, reverse=bool(after))
        if after:
            return PatchReview("after", tuple(changes), (), tuple(after), ())
        if write:
            # 排队拿锁和预演均可能耗时，托管调用方在首次写入前再核对一次授权。
            if before_write:
                before_write()
            for rel, content in target.items():
                if _read_target(root, rel) != content:
                    raise ValueError(f"预演期间基线发生变化 {rel}")
            for rel, pair in changes.items():
                _write_target(root, rel, *pair)
        for rel, pair in changes.items():
            if _read_target(root, rel) != pair[int(write)]:
                raise ValueError(f"应用后文件内容与交付清单不符 {rel}")
        return PatchReview("before", tuple(changes), tuple(before), (), (), written=write)


def inspect_patch(repo: Path, patch: Path, *, write: bool = False,
                  expected_candidate_digest: str | None = None) -> list[str]:
    """保持既有严格回放接口。恢复写回状态时使用 reconcile_patch。"""
    review = reconcile_patch(repo, patch, write=write, expected_candidate_digest=expected_candidate_digest)
    if review.status != "before":
        raise ValueError(f"与运行前基线不一致 {review.status}，请先核对 {', '.join(review.conflicts or review.after)}")
    return list(review.paths)


def verify_delivery_pair(patch: Path, delivery: FrozenDelivery, *, directory: Path) -> dict:
    """从私有快照恢复写前内容，校验补丁路径、真实预演结果与候选绑定。"""
    data, manifest = read_patch(patch)
    changes = delivery.changes()
    expected = {
        "version": 1, "sha256": _digest(data), "files": change_hashes(changes),
        "baseline_digest": delivery.baseline_digest, "changes_digest": delivery.changes_digest,
        "candidate_digest": delivery.candidate_digest, "delivery_id": delivery.digest,
    }
    if manifest != expected:
        raise ValueError("已发布补丁与冻结交付清单不符")
    target = {name: before for name, (before, _) in changes.items()}
    if _preview(data, manifest["files"], target, directory=directory) != changes:
        raise ValueError("已发布补丁不能重建原候选版本")
    return manifest


def _write_payload(path: Path, data: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def export_patch(changes: Changes, dest: Path, *, baseline_digest: str | None = None,
                 delivery_id: str | None = None) -> Path | None:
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
        if delivery_id is not None:
            manifest["delivery_id"] = delivery_id
        sidecar = Path(str(dest) + ".json")
        if sidecar.exists() or sidecar.is_symlink():
            raise FileExistsError(f"交付清单已经存在 {sidecar}")
        _write_payload(dest, diff.stdout)
        _write_payload(sidecar, json.dumps(manifest, indent=2).encode())
        return dest

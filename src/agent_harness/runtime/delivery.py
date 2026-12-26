"""从可信终态重建补丁。完整的不可变目录是交付依据，登记与兼容路径均可补建。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from filelock import FileLock

from agent_harness.config import AgentConfig
from agent_harness.loop.checkpoint import Snapshot, SnapshotV2, checkpoint_lock, load_snapshot
from agent_harness.runtime.spec import RunSpec
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.sandbox.patch import FrozenDelivery, checked_path, export_patch, freeze_delivery, verify_delivery_pair
from agent_harness.schemas import StopReason
from agent_harness.tools.development import create_exclusive


class DeliveryConflict(ValueError):
    """已有产物、登记或用户指定的输出路径与本次冻结内容不一致。"""


def check_output_paths(path: Path, out_patch: Path | None) -> None:
    """升级旁路可能尚不存在，单看文件是否已经占用会破坏下一次恢复。"""
    if out_patch is None:
        return
    checkpoint = path.resolve()
    root = str(checkpoint).removesuffix(".v2")
    reserved = {checkpoint, Path(root), Path(root + ".lock"), Path(str(checkpoint) + ".v2")}
    for output in (out_patch, Path(str(out_patch) + ".json")):
        target = output.resolve()
        if any(target.is_relative_to(item) for item in reserved):
            raise DeliveryConflict("补丁或清单路径不能占用检查点、升级旁路或根锁")


@dataclass(frozen=True, slots=True)
class PublishedDelivery:
    delivery_id: str
    candidate_digest: str
    patch: Path
    patch_sha256: str
    manifest_sha256: str
    paths: tuple[str, ...]

    @property
    def manifest(self) -> Path:
        return Path(str(self.patch) + ".json")

    def index_entry(self) -> dict:
        return {
            "version": 1, "delivery_id": self.delivery_id, "candidate_digest": self.candidate_digest,
            "patch_sha256": self.patch_sha256, "manifest_sha256": self.manifest_sha256,
        }


RegisterDelivery = Callable[[PublishedDelivery], None]


def _sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _directory(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or path.resolve() != path.absolute():
        raise DeliveryConflict("交付目录不能指向链接")
    return path


def _check_file(path: Path, expected: bytes) -> None:
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.read_bytes() != expected)):
        raise DeliveryConflict(f"交付文件已存在且内容不符 {path.name}")


def _install(path: Path, data: bytes) -> None:
    _check_file(path, data)
    if not path.exists():
        try:
            create_exclusive(path, data)
        except FileExistsError:
            _check_file(path, data)
        _sync_directory(path.parent)


def _verify(folder: Path, delivery: FrozenDelivery, scratch: Path) -> PublishedDelivery:
    if (not folder.is_dir() or folder.resolve() != folder or
            {p.name for p in folder.iterdir()} != {"changes.patch", "changes.patch.json"}):
        raise DeliveryConflict("交付目录残缺或含额外文件，拒绝覆盖")
    patch = folder / "changes.patch"
    sidecar = folder / "changes.patch.json"
    try:
        meta = verify_delivery_pair(patch, delivery, directory=scratch)
    except ValueError as exc:
        raise DeliveryConflict(f"已发布补丁核对失败 {exc}") from exc
    return PublishedDelivery(
        delivery_id=delivery.digest, candidate_digest=delivery.candidate_digest, patch=patch,
        patch_sha256=meta["sha256"], manifest_sha256=sha256(sidecar.read_bytes()).hexdigest(),
        paths=tuple(sorted(meta["files"])),
    )


def _publish_directory(staged: Path, folder: Path) -> None:
    _sync_directory(staged)
    if folder.exists() or folder.is_symlink():
        raise DeliveryConflict("发布目标已存在，拒绝覆盖")
    staged.rename(folder)
    _sync_directory(folder.parent)


def _copy_output(receipt: PublishedDelivery, out_patch: Path, store: Path) -> None:
    """兼容旧的两个输出路径。先核对双方，再补齐缺失文件，不共享可变文件内容。"""
    if out_patch.resolve() == receipt.patch and not out_patch.is_symlink():
        return
    if out_patch.resolve().is_relative_to(store):
        raise DeliveryConflict("指定的补丁输出不能写入内部交付目录")
    data, manifest = receipt.patch.read_bytes(), receipt.manifest.read_bytes()
    if sha256(data).hexdigest() != receipt.patch_sha256 or sha256(manifest).hexdigest() != receipt.manifest_sha256:
        raise DeliveryConflict("导出时交付字节发生变化")
    sidecar = Path(str(out_patch) + ".json")
    _check_file(out_patch, data)
    _check_file(sidecar, manifest)
    _install(sidecar, manifest)
    _install(out_patch, data)


def publish_delivery(delivery: FrozenDelivery, store: Path, *, out_patch: Path | None = None,
                     register: RegisterDelivery | None = None) -> PublishedDelivery | None:
    """按冻结 ID 互斥发布。服务可用幂等数据库登记替换本地索引。"""
    changes = delivery.changes()
    if not changes:
        return None
    store = _directory(store.absolute())
    delivery_id = delivery.digest
    folder = store / delivery_id
    scratch = _directory(store / ".staging")
    lock = _directory(store / ".locks") / (delivery_id + ".lock")
    with FileLock(lock, timeout=30):
        if not folder.exists() and not folder.is_symlink():
            with tempfile.TemporaryDirectory(dir=scratch, prefix=delivery_id[:12] + "-") as work:
                staged = Path(work) / "bundle"
                staged.mkdir()
                export_patch(changes, staged / "changes.patch", baseline_digest=delivery.baseline_digest,
                             delivery_id=delivery_id)
                _verify(staged, delivery, scratch)
                _publish_directory(staged, folder)
        receipt = _verify(folder, delivery, scratch)
        if register is None:
            entry = _directory(store / ".index") / (delivery_id + ".json")
            _install(entry, json.dumps(receipt.index_entry(), sort_keys=True).encode())
        else:
            register(receipt)
        if out_patch is not None:
            _copy_output(receipt, out_patch.absolute(), store)
        return receipt


def recover_delivery(path: Path, *, out_patch: Path | None = None, expected_task: str | None = None,
                     register: RegisterDelivery | None = None) -> tuple[SnapshotV2, PublishedDelivery | None]:
    """仅依赖私有 V2 终态和 Git，完全绕开模型、沙盒、原仓库与 MCP 初始化。"""
    path = path.resolve(strict=True)
    check_output_paths(path, out_patch)
    with checkpoint_lock(path):
        snapshot = load_snapshot(path)
        if not isinstance(snapshot, SnapshotV2):
            raise ValueError("V1 缺少写前字节，不能脱离原仓库补交付")
        if expected_task is not None and snapshot.task != expected_task:
            raise ValueError("任务与检查点不一致")
        if snapshot.state != "finished" or snapshot.delivery is None:
            raise ValueError("只有已结束的 V2 检查点能够补交付")
        receipt = publish_delivery(snapshot.delivery, path.parent / "deliveries", out_patch=out_patch,
                                   register=register)
        return snapshot, receipt


async def recover_legacy_delivery(path: Path, *, repo: Path, config: AgentConfig, development: bool = False,
                                  out_patch: Path | None = None, expected_task: str | None = None
                                  ) -> tuple[Snapshot, PublishedDelivery | None]:
    """旧格式仅在原始指纹、工具与工作区能全部复核时允许重建，不沿用未绑定的验收结论。"""
    from agent_harness.loop.checkpoint import verify_legacy
    from agent_harness.loop.engine import initial_context
    from agent_harness.runtime.executor import open_run

    path = path.resolve(strict=True)
    check_output_paths(path, out_patch)
    with checkpoint_lock(path):
        state = load_snapshot(path)
        if (state.version != 1 or state.state != "finished" or not state.stop
                or StopReason(state.stop) == StopReason.ERROR):
            raise ValueError("缺少可重建的 V1 终态")
        if state.cursor.edited and not state.files:
            raise ValueError("旧终态记录了编辑，但未保存目标文件")
        if expected_task is not None and state.task != expected_task:
            raise ValueError("任务与检查点不一致")
        spec = RunSpec.create(source="cli", config=config, repo=repo, task=state.task, development=development)
        async with open_run(spec) as session:
            messages, tools, *_ = await initial_context(config, state.task, session.registry, session.memory_bundle)
            box = session.sandbox
            verify_legacy(state, box, config, tools, messages)
            for name, text in state.files.items():
                target = checked_path(box.root, name)
                before = target.read_bytes() if target.exists() else None
                if before is None and not development:
                    raise ValueError("旧保护模式没有新建文件权限")
                target.parent.mkdir(exist_ok=True, parents=True)
                after = text.encode("utf8")
                target.write_bytes(after)
                box.changes[name] = (before, after)
            candidate = freeze_candidate(box)
            final = state.cursor.closeout
            if final and final.net_files is not None and final.net_files != len(candidate.changes):
                raise ValueError("旧终态记录的净变更数不符")
            if final and final.candidate_digest and final.candidate_digest != candidate.digest:
                raise ValueError("旧终态记录的候选与重建结果不符")
            frozen = freeze_delivery(candidate, run_id=state.run_id, stop_reason=state.stop, closeout=None)
        return state, publish_delivery(frozen, path.parent / "deliveries", out_patch=out_patch)

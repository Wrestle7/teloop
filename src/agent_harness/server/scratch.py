"""托管临时副本。只在持有对应根锁且已核实数据库代次时使用。"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import time

from agent_harness.sandbox.patch import manifest_digest


class WorkspaceCleanupError(RuntimeError):
    """无法确认托管副本的归属或回收情况，禁止宣告正常结束。"""


def _direct(path: Path, *, directory: bool) -> os.stat_result:
    meta = path.lstat()
    if ((os.name == "nt" and meta.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            or not (stat.S_ISDIR(meta.st_mode) if directory else stat.S_ISREG(meta.st_mode))
            or not directory and meta.st_nlink != 1):
        raise WorkspaceCleanupError("临时副本包含非预期链接或特殊文件")
    return meta


class AttemptScratch:
    """目录名仅来自数据库代次。独立凭据绑定根、尝试、归属及真实目录身份。"""

    def __init__(self, folder: Path, row: dict):
        self.folder = folder
        self.owner = {k: row[k] for k in ("root_run_id", "run_id", "generation", "owner_id", "config_digest")}
        if (folder.name != row["root_run_id"] or type(row["generation"]) is not int
                or row["generation"] < 1 or not row["latest"]):
            raise WorkspaceCleanupError("托管目录与当前尝试不匹配")
        self.path = folder / f"w{row['generation']}"
        self.seal = folder / f".w{row['generation']}.owner"

    def _parent(self):
        _direct(self.folder, directory=True)
        if self.folder.resolve(strict=True) != self.folder:
            raise WorkspaceCleanupError("任务存储目录被替换")

    def _identity(self) -> bytes:
        info = _direct(self.path, directory=True)
        return manifest_digest({**self.owner, "device": info.st_dev, "inode": info.st_ino}).encode("ascii")

    def create(self) -> Path:
        self._parent()
        self.path.mkdir(mode=0o700)
        # 在复制首个文件前落盘。文件与工作区同级，永远不会交给工具。
        with self.seal.open("xb") as handle:
            handle.write(self._identity())
            handle.flush()
            os.fsync(handle.fileno())
        return self.path

    def _check(self):
        self._parent()
        meta = _direct(self.seal, directory=False)
        if meta.st_size != 64 or self.seal.read_bytes() != self._identity():
            raise WorkspaceCleanupError("临时副本身份不匹配")
        # 不跟随软链接、目录联接或挂载，不改写硬链接目标的属性。
        pending = [self.path]
        while pending:
            parent = pending.pop()
            for child in parent.iterdir():
                is_dir = stat.S_ISDIR(child.lstat().st_mode)
                info = _direct(child, directory=is_dir)
                if is_dir:
                    if os.name != "nt" and child.is_mount():
                        raise WorkspaceCleanupError("临时副本包含挂载点")
                    pending.append(child)
                elif os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                    child.chmod(stat.S_IWRITE)

    def reap(self) -> None:
        """正常收尾和异常重启共用同一校验。发现未知目录时原地保留并显式报错。"""
        try:
            self._parent()
            if not os.path.lexists(self.path):
                return
            for retry in range(4):
                self._check()
                try:
                    shutil.rmtree(self.path)
                    self.seal.unlink()
                    return
                except PermissionError:
                    if retry == 3:
                        raise
                    time.sleep(0.1 * (retry + 1))
        except OSError as exc:
            raise WorkspaceCleanupError("托管副本回收失败") from exc

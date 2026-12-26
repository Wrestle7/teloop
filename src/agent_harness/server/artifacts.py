"""只接受已登记交付 ID。写回确认独立于模型、工具与运行审批。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path, PurePosixPath
import re
import secrets
import sqlite3
import subprocess
import tempfile
import time
from typing import TYPE_CHECKING

import anyio

from agent_harness.loop.checkpoint import SnapshotV2, checkpoint_lock, load_snapshot
from agent_harness.runtime.delivery import PublishedDelivery, publish_delivery
from agent_harness.sandbox.patch import PatchReview, manifest_digest, reconcile_patch
from agent_harness.server.access import Principal, digest
from agent_harness.server.managed_store import StoreError, append_event, attempt, conflict
from agent_harness.server.storage import SQLiteRunStore

if TYPE_CHECKING:
    from agent_harness.server.service import ManagedRunService


_NAMES = {"patch": "changes.patch", "manifest": "changes.patch.json"}
_FILE_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


async def _settled(action):
    """同步写入不能被取消。在返回取消结果前等待工作线程和登记操作结束。"""
    work = asyncio.create_task(action)
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            complete = asyncio.gather(work, return_exceptions=True)
            while not complete.done():
                try:
                    await asyncio.shield(complete)
                except asyncio.CancelledError:
                    # 外层可重复发出取消，不能把它透传给仍在持锁的工作线程。
                    continue
        raise


def _read(root: Path, row: dict, artifact: dict) -> bytes:
    rel = PurePosixPath(artifact["relative_path"])
    kind = artifact["kind"]
    if (kind not in _NAMES or len(rel.parts) != 4 or rel.parts[:2] != (row["root_run_id"], "deliveries")
            or rel.name != _NAMES[kind] or not re.fullmatch("[0-9a-f]{64}", rel.parts[2])
            or rel.as_posix() != artifact["relative_path"] or "\\" in str(rel) or ":" in str(rel)
            or artifact["candidate_digest"] != row["candidate_digest"]):
        raise StoreError(409, "产物登记与当前候选不一致")
    path = root.joinpath(*rel.parts)
    try:
        if (not path.is_relative_to(root) or path.resolve(strict=True) != path
                or not path.is_file() or path.stat().st_nlink != 1):
            raise StoreError(409, "已登记的文件不可用")
        data = path.read_bytes()
    except OSError as exc:
        raise StoreError(409, "已登记的文件不可用") from exc
    if sha256(data).hexdigest() != artifact["sha256"]:
        raise StoreError(409, "交付文件摘要不符")
    return data


async def register_delivery(store: SQLiteRunStore, root: Path, row: dict,
                            receipt: PublishedDelivery) -> list[dict]:
    """发布完成后在单个事务内登记一对文件，重复提交同一版本时沿用已有 ID。"""
    items = []
    bound = {**row, "candidate_digest": receipt.candidate_digest}
    for kind, path, checksum in (("patch", receipt.patch, receipt.patch_sha256),
                                 ("manifest", receipt.manifest, receipt.manifest_sha256)):
        entry = dict(kind=kind, relative_path=path.relative_to(root).as_posix(), sha256=checksum,
                     candidate_digest=receipt.candidate_digest)
        if path.parent.name != receipt.delivery_id:
            raise StoreError(409, "交付目录与交付 ID 不一致")
        entry["size"] = len(await asyncio.to_thread(_read, root, bound, entry))
        items.append(entry)
    return await store.register_artifacts(row["run_id"], row["generation"],
                                          candidate_digest=receipt.candidate_digest, artifacts=items)


def _review(repo: Path, repo_id: str, files: dict[str, bytes], *,
            before_write: Callable[[], None] | None = None) -> PatchReview:
    from agent_harness.server.service import repo_identity

    def guard():
        if repo_identity(repo) != repo_id:
            raise StoreError(409, "登记仓库的身份已变化")
        before_write()

    # 后续预演和写回只消费本次已核对过的字节，避免按路径重新读取另一份同名文件。
    with tempfile.TemporaryDirectory(prefix="teloop-review-") as directory:
        for kind, data in files.items():
            (Path(directory) / _NAMES[kind]).write_bytes(data)
        if repo_identity(repo) != repo_id:
            raise StoreError(409, "登记仓库的身份已变化")
        return reconcile_patch(repo, Path(directory) / _NAMES["patch"], write=before_write is not None,
                               before_write=guard if before_write else None)


class Artifacts:
    def __init__(self, service: ManagedRunService, store: SQLiteRunStore, *, preview_ttl_sec: float):
        self.service, self.store = service, store
        self.ttl = preview_ttl_sec

    async def start(self) -> None:
        def init(db):
            db.execute("CREATE TABLE IF NOT EXISTS write_grants (digest TEXT PRIMARY KEY, "
                       "run_id TEXT NOT NULL REFERENCES run_control, binding TEXT NOT NULL, "
                       "expires REAL NOT NULL, status TEXT NOT NULL, result TEXT)")
            db.execute("CREATE INDEX IF NOT EXISTS grant_run ON write_grants(run_id,status)")

        await self.store.write(init)

    async def finalize(self, owner: str, run_id: str, version: int) -> None:
        row = await self.store.get_attempt(owner, run_id)
        path = self.service.checkpoint_path(row["root_run_id"])
        try:
            with checkpoint_lock(path):
                row = await self.store.read(lambda db: attempt(db, run_id, owner, latest=True, state_version=version))
                if row["status"] != "finished" or row["cancel_requested"]:
                    raise conflict(row, "只允许从当前已结束的尝试补交付")
                state = await asyncio.to_thread(load_snapshot, path)
                if (not isinstance(state, SnapshotV2) or state.state != "finished" or state.delivery is None
                        or state.run_id != run_id or state.root_run_id != row["root_run_id"]
                        or row["candidate_digest"] not in {None, state.delivery.candidate_digest}):
                    raise conflict(row, "终态与当前尝试不匹配")
                receipt = await _settled(asyncio.to_thread(publish_delivery, state.delivery, path.parent / "deliveries"))
                if receipt:
                    await register_delivery(self.store, self.service.root, row, receipt)
                else:
                    await self.store.register_artifacts(run_id, row["generation"],
                                                        candidate_digest=state.delivery.candidate_digest, artifacts=[])
        except _FILE_ERRORS as exc:
            raise conflict(row, "根任务占用或冻结交付无法核验") from exc

    async def _pair(self, owner: str, run_id: str, artifact_id: str) -> tuple[dict, dict, dict[str, bytes]]:
        def lookup(db):
            row = attempt(db, run_id, owner)
            entries = db.execute("SELECT * FROM run_artifacts WHERE run_id=? AND kind IN ('patch','manifest')",
                                 (run_id,)).fetchall()
            by_kind = {item["kind"]: dict(item) for item in entries}
            if not any(item["artifact_id"] == artifact_id for item in entries):
                raise StoreError(404, "没有此产物")
            if set(by_kind) != _NAMES.keys() or len({PurePosixPath(e["relative_path"]).parent for e in entries}) != 1:
                raise conflict(row, "交付登记不完整")
            return row, by_kind

        row, entries = await self.store.read(lookup)
        files = {k: await asyncio.to_thread(_read, self.service.root, row, e) for k, e in entries.items()}
        return row, entries, files

    async def download(self, owner: str, run_id: str, artifact_id: str) -> tuple[str, bytes]:
        _, entries, data = await self._pair(owner, run_id, artifact_id)
        kind = next(k for k, entry in entries.items() if entry["artifact_id"] == artifact_id)
        return _NAMES[kind], data[kind]

    async def review(self, actor: Principal, run_id: str, artifact_id: str, *,
                     confirmation: str | None = None) -> dict:
        row, entries, files = await self._pair(actor.owner_id, run_id, artifact_id)
        if entries["patch"]["artifact_id"] != artifact_id:
            raise StoreError(422, "请指定补丁 ID")
        if not row["latest"] or row["status"] != "finished" or row["cancel_requested"]:
            raise conflict(row, "只有当前完成的尝试可写回")
        request = row["request"]
        alias = request["repo_alias"]
        repo = self.service.repos.get(alias)
        identity = request.get("_repo_identity")
        if repo is None or not identity:
            raise conflict(row, "原仓库未登记")
        binding = manifest_digest({
            "owner": actor.owner_id, "holder": actor.holder, "repo": identity, "alias": alias,
            "run": run_id, "root": row["root_run_id"], "generation": row["generation"],
            "version": row["state_version"], "candidate": row["candidate_digest"],
            "artifact_id": artifact_id, "files": {k: v["sha256"] for k, v in entries.items()},
        })

        def check(db: sqlite3.Connection) -> None:
            attempt(db, run_id, actor.owner_id, generation=row["generation"], state_version=row["state_version"])

        async def apply_once() -> PatchReview:
            key = digest(confirmation)

            def consume(db):
                check(db)
                result = db.execute("UPDATE write_grants SET status='started' WHERE digest=? AND binding=? "
                                    "AND run_id=? AND status='issued' AND expires>?",
                                    (key, binding, run_id, time.time()))
                if result.rowcount != 1:
                    raise conflict(row, "写回凭据无效、已过期或已使用，请重新预演")

            await self.store.write(consume)
            outcome = "needs_review"

            def still_authorized(db):
                check(db)
                current = time.time()
                if actor.kind == "session" and not db.execute(
                    "SELECT 1 FROM web_sessions WHERE digest=? AND owner_id=? AND expires>?",
                    (actor.holder, actor.owner_id, current),
                ).fetchone():
                    return False
                return bool(db.execute(
                    "SELECT 1 FROM write_grants WHERE digest=? AND binding=? AND run_id=? "
                    "AND status='started' AND expires>?", (key, binding, run_id, current),
                ).fetchone())

            def authorize():
                nonlocal outcome
                if not self.store.read_now(still_authorized):
                    outcome = "expired"
                    raise conflict(row, "等待期间确认已失效，未写入，请重新预演")

            try:
                done = await asyncio.to_thread(_review, repo, identity, files, before_write=authorize)
                outcome = "written" if done.written else done.status
                return done
            finally:
                def record(db):
                    db.execute("UPDATE write_grants SET status='settled',result=? WHERE digest=?", (outcome, key))
                    append_event(db, run_id, "apply_result", {"artifact_id": artifact_id, "result": outcome})

                await self.store.write(record)

        try:
            result = (await _settled(apply_once()) if confirmation is not None else
                      await asyncio.to_thread(_review, repo, identity, files))
        except _FILE_ERRORS as exc:
            raise conflict(row, "文件核对或写回未完成，请重新预演") from exc
        reply = {"repo_alias": alias, "artifact_id": artifact_id, **asdict(result)}
        if result.status in {"mixed", "drift"}:
            raise StoreError(409, "目标混合或漂移，已停止写回", reply)
        if confirmation is None and result.status == "before":
            value = secrets.token_urlsafe(32)
            expires = time.time() + self.ttl

            def offer(db):
                check(db)
                db.execute("DELETE FROM write_grants WHERE status='issued' AND (run_id=? OR expires<=?)",
                           (run_id, time.time()))
                db.execute("INSERT INTO write_grants VALUES (?,?,?,?,'issued',NULL)",
                           (digest(value), run_id, binding, expires))

            await self.store.write(offer)
            reply.update(confirmation=value, expires_at=expires)
        return reply

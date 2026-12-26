"""v1 读写独立的 runs 表，托管记录只由具有归属检查的接口访问。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import aiosqlite
from pydantic import BaseModel, ConfigDict

from agent_harness.server.managed_store import ManagedStoreMixin


RunStatus = Literal["running", "completed", "failed", "cancelled"]


class RunRecord(BaseModel):
    """单次 Agent 服务运行的持久化记录契约。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    status: RunStatus
    provider: str
    model: str
    repo_path: str
    task: str
    stop_reason: str | None = None
    steps_used: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    trace_path: str | None = None
    final_answer: str = ""
    error: str | None = None
    created_at: str
    finished_at: str | None = None


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    task TEXT NOT NULL,
    stop_reason TEXT,
    steps_used INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    trace_path TEXT,
    final_answer TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs (created_at DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SQLiteRunStore(ManagedStoreMixin):
    """基于 aiosqlite 的轻量运行记录存储。"""

    def __init__(self, db_path: str | Path, *, legacy_owner: str | None = None) -> None:
        self.db_path = Path(db_path).resolve()
        self.legacy_owner = legacy_owner

    async def init(self) -> None:
        await self.migrate(_SCHEMA_SQL)

    async def create_run(self, record: RunRecord) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO runs (
                    run_id, status, provider, model, repo_path, task,
                    stop_reason, steps_used, total_tokens, cost_usd,
                    trace_path, final_answer, error, created_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.status,
                    record.provider,
                    record.model,
                    record.repo_path,
                    record.task,
                    record.stop_reason,
                    record.steps_used,
                    record.total_tokens,
                    record.cost_usd,
                    record.trace_path,
                    record.final_answer,
                    record.error,
                    record.created_at,
                    record.finished_at,
                ),
            )
            await db.commit()

    async def finish_run(
        self,
        run_id: str,
        *,
        status: RunStatus,
        stop_reason: str | None = None,
        steps_used: int = 0,
        total_tokens: int = 0,
        cost_usd: float = 0.0,
        trace_path: str | None = None,
        final_answer: str = "",
        error: str | None = None,
    ) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE runs
                SET status = ?,
                    stop_reason = ?,
                    steps_used = ?,
                    total_tokens = ?,
                    cost_usd = ?,
                    trace_path = COALESCE(?, trace_path),
                    final_answer = ?,
                    error = ?,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    stop_reason,
                    steps_used,
                    total_tokens,
                    cost_usd,
                    trace_path,
                    final_answer,
                    error,
                    utc_now_iso(),
                    run_id,
                ),
            )
            await db.commit()

    @staticmethod
    def _row_to_record(row: aiosqlite.Row) -> RunRecord:
        return RunRecord(
            run_id=row["run_id"],
            status=row["status"],
            provider=row["provider"],
            model=row["model"],
            repo_path=row["repo_path"],
            task=row["task"],
            stop_reason=row["stop_reason"],
            steps_used=row["steps_used"],
            total_tokens=row["total_tokens"],
            cost_usd=row["cost_usd"],
            trace_path=row["trace_path"],
            final_answer=row["final_answer"],
            error=row["error"],
            created_at=row["created_at"],
            finished_at=row["finished_at"],
        )

    async def get_run(self, run_id: str) -> RunRecord | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)) as cursor:
                row = await cursor.fetchone()
                return self._row_to_record(row) if row is not None else None

    async def list_runs(self, *, limit: int = 20) -> list[RunRecord]:
        safe_limit = max(1, min(limit, 100))
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?",
                (safe_limit,),
            ) as cursor:
                rows = await cursor.fetchall()
                return [self._row_to_record(r) for r in rows]

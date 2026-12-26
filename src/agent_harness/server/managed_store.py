"""托管运行控制、查询投影与版本化迁移。所有状态写入均通过 SQLite 短事务。"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
import time
from typing import Any, TypeVar
from uuid import uuid4

from filelock import FileLock

from agent_harness.schemas import LimitReason, StopReason


VERSION = 4
ACTIVE = ("running", "waiting_approval", "cancelling", "finalizing")
TERMINAL = ("finished", "error", "cancelled")
_PHASES = {
    "running": {"waiting_approval", "cancelling", "finalizing", "interrupted", "needs_reconciliation", *TERMINAL},
    "waiting_approval": {"running", "cancelling", "interrupted", "needs_reconciliation", "error", "cancelled"},
    "cancelling": {"cancelled", "error"},
    "finalizing": {"cancelling", "interrupted", "needs_reconciliation", *TERMINAL},
    "interrupted": {"needs_reconciliation", "finalizing", *TERMINAL},
    "needs_reconciliation": {"interrupted", "cancelled"},
}
_SCHEMA = """
CREATE TABLE run_control (
    run_id TEXT PRIMARY KEY, root_run_id TEXT NOT NULL, parent_run_id TEXT, owner_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'v2' CHECK (source='v2'), generation INTEGER NOT NULL,
    status TEXT NOT NULL, state_version INTEGER NOT NULL DEFAULT 1,
    idempotency_key TEXT, fingerprint TEXT, request_json TEXT NOT NULL, config_digest TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, heartbeat REAL NOT NULL,
    checkpoint_seq INTEGER NOT NULL DEFAULT 0, control_seq INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0, operation_json TEXT, summary_json TEXT,
    stop_reason TEXT, reason TEXT, budget_json TEXT, candidate_digest TEXT,
    last_seq INTEGER NOT NULL DEFAULT 0, event_floor INTEGER NOT NULL DEFAULT 0,
    UNIQUE(owner_id, idempotency_key), UNIQUE(root_run_id, generation)
);
CREATE INDEX control_owner_time ON run_control(owner_id,created_at DESC);
CREATE UNIQUE INDEX one_active_root ON run_control(root_run_id)
    WHERE status IN ('running','waiting_approval','cancelling','finalizing');
CREATE TABLE run_commands (
    root_run_id TEXT NOT NULL, seq INTEGER NOT NULL, run_id TEXT NOT NULL REFERENCES run_control,
    command_id TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY(root_run_id,seq)
);
CREATE TABLE approvals (
    run_id TEXT NOT NULL REFERENCES run_control, approval_id TEXT NOT NULL, generation INTEGER NOT NULL,
    status TEXT NOT NULL, action_json TEXT NOT NULL, digest TEXT NOT NULL, expires_at REAL NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run_id,approval_id)
);
CREATE UNIQUE INDEX one_pending_approval ON approvals(run_id) WHERE status='pending';
CREATE TABLE run_nodes (
    run_id TEXT NOT NULL REFERENCES run_control, node_id TEXT NOT NULL, status TEXT NOT NULL,
    step INTEGER NOT NULL, PRIMARY KEY(run_id,node_id)
);
CREATE TABLE run_usage (
    root_run_id TEXT NOT NULL, request_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES run_control,
    node_id TEXT NOT NULL, step INTEGER NOT NULL, attempt_no INTEGER NOT NULL, phase TEXT NOT NULL,
    sent INTEGER NOT NULL, reserve_usd REAL NOT NULL, input_digest TEXT, pricing_digest TEXT, usage_json TEXT,
    PRIMARY KEY(root_run_id,request_id), UNIQUE(root_run_id,node_id,step,attempt_no)
);
CREATE TABLE run_events (
    run_id TEXT NOT NULL REFERENCES run_control, seq INTEGER NOT NULL, timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL, step INTEGER NOT NULL, payload_json TEXT NOT NULL,
    source TEXT, file_id TEXT, line_offset INTEGER, command_id TEXT,
    PRIMARY KEY(run_id,seq), UNIQUE(run_id,source,file_id,line_offset), UNIQUE(run_id,command_id)
);
CREATE TABLE projection_offsets (
    run_id TEXT NOT NULL REFERENCES run_control, source TEXT NOT NULL, file_id TEXT NOT NULL,
    offset INTEGER NOT NULL, incomplete INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run_id,source,file_id)
);
CREATE TABLE run_artifacts (
    run_id TEXT NOT NULL REFERENCES run_control, artifact_id TEXT NOT NULL, kind TEXT NOT NULL,
    sha256 TEXT NOT NULL, relative_path TEXT NOT NULL, candidate_digest TEXT NOT NULL, size INTEGER,
    PRIMARY KEY(run_id,artifact_id), UNIQUE(run_id,kind)
);
CREATE TABLE verification_results (
    run_id TEXT NOT NULL REFERENCES run_control, revision INTEGER NOT NULL, candidate_digest TEXT,
    evidence_json TEXT NOT NULL, PRIMARY KEY(run_id,revision)
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True)


class StoreError(RuntimeError):
    def __init__(self, status_code: int, detail: str, current: dict | None = None):
        self.status_code, self.detail, self.current = status_code, detail, current
        super().__init__(detail)


def _upgrade(path: Path, legacy_sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".migration.lock", timeout=15):
        with closing(sqlite3.connect(path, timeout=10, isolation_level=None)) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise RuntimeError("数据库格式高于当前服务版本")
            if version < VERSION:
                db.execute("BEGIN IMMEDIATE")
                try:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                        # 使用第二个只读连接备份包含 WAL 的一致视图，保留原表和原文件。
                        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f"{path.name}.v{version}-",
                                                         suffix=".bak", delete=False) as copy:
                            backup = Path(copy.name)
                        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader, \
                                closing(sqlite3.connect(backup)) as target:
                            reader.backup(target)
                            if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                                raise RuntimeError("数据库升级前备份验证失败")
                    # executescript 会隐式提交外层事务。迁移语句不含触发器，逐条执行。
                    for sql in ((legacy_sql + _SCHEMA) if version < 2 else "").split(";"):
                        if sql.strip():
                            db.execute(sql)
                    if version < 3:
                        # V2 的执行记录和原始事件不改写。缺失的早期节点信息不反推。
                        db.execute("ALTER TABLE run_nodes ADD COLUMN detail_json TEXT")
                        db.execute("ALTER TABLE run_usage ADD COLUMN retry_of TEXT")
                    if version < 4:
                        # 独立保存实际能力和批准过的经验。裁剪历史事件后仍可核验，旧任务不推断调用。
                        db.execute("CREATE TABLE run_mcp (run_id TEXT NOT NULL REFERENCES run_control, "
                                   "server_id TEXT NOT NULL, loaded_json TEXT, called_json TEXT NOT NULL DEFAULT '[]', "
                                   "PRIMARY KEY(run_id,server_id))")
                        db.execute("CREATE TABLE run_memory (run_id TEXT PRIMARY KEY REFERENCES run_control, "
                                   "detail_json TEXT NOT NULL)")
                        db.execute("CREATE TABLE lesson_reviews (id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, "
                                   "source_run TEXT NOT NULL UNIQUE REFERENCES run_control, source_root TEXT NOT NULL, "
                                   "source_task TEXT NOT NULL, repo_digest TEXT NOT NULL, version INTEGER NOT NULL, "
                                   "status TEXT NOT NULL, public_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
                        db.execute("CREATE INDEX lesson_scope ON lesson_reviews(owner_id, repo_digest, status)")
                        db.execute("CREATE TABLE lesson_snapshots (root_run_id TEXT PRIMARY KEY REFERENCES run_control, "
                                   "repo_digest TEXT NOT NULL, bindings_json TEXT NOT NULL)")
                    db.execute(f"PRAGMA user_version={VERSION}")
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            db.execute("PRAGMA journal_mode=WAL")


T = TypeVar("T")


def _lookup(db: sqlite3.Connection, owner: str, key: str | None, fingerprint: str | None) -> dict | None:
    if not key:
        return None
    prior = db.execute("SELECT run_id,fingerprint FROM run_control WHERE owner_id=? AND idempotency_key=?",
                       (owner, key)).fetchone()
    if not prior:
        return None
    if prior["fingerprint"] != fingerprint:
        raise StoreError(409, "幂等键已经绑定其他参数")
    return {**attempt(db, prior["run_id"], owner), "replayed": True}


def _limit_reason(row: dict, db: sqlite3.Connection | None) -> LimitReason | None:
    """旧版只信任同根、同配置的主循环停止事件。新的模型动作会使先前限额结论失效。"""
    stop = row["stop_reason"]
    if stop == StopReason.MAX_STEPS:
        return LimitReason.STEP_LIMIT
    if stop not in (None, StopReason.MAX_COST):
        return None
    recorded = LimitReason.recorded((row["summary"] or {}).get("limit_reason"))
    if recorded or db is None or row["status"] in {"error", "cancelled", "needs_reconciliation"}:
        return recorded
    if not stop and row["status"] not in {"interrupted", "waiting_approval", "finalizing"}:
        return None
    event = db.execute(
        "SELECT e.event_type,e.payload_json FROM run_control c JOIN run_events e USING(run_id) "
        "WHERE c.root_run_id=? AND c.owner_id=? AND c.config_digest=? AND c.generation<=? AND e.source='main' "
        "AND e.event_type IN ('guardrail_triggered','llm_request','llm_response','request_reserved',"
        "'request_sent','request_settled','trace_invalid','trace_incomplete') "
        "ORDER BY c.generation DESC,e.seq DESC LIMIT 1",
        (row["root_run_id"], row["owner_id"], row["config_digest"], row["generation"]),
    ).fetchone()
    if not event or event["event_type"] != "guardrail_triggered":
        return None
    data = json.loads(event["payload_json"])
    reason = data.get("reason")
    if reason == StopReason.MAX_STEPS and not stop:
        return LimitReason.STEP_LIMIT
    if reason == StopReason.MAX_COST:
        # 旧引擎仅在累计费用触发检查时同时记录该数值，不能只看 max_cost 枚举。
        spent = data.get("total_cost_usd")
        maximum = row["request"].get("_effective", {}).get("max_cost_usd")
        if type(spent) in {float, int} and type(maximum) in {float, int} and spent >= maximum > 0:
            return LimitReason.COST_LIMIT
    return LimitReason.recorded(data.get("limit_reason")) or LimitReason.recorded(reason)


def _summary(row: dict, db: sqlite3.Connection | None = None) -> dict:
    from .projection import code, safe_budget, safe_effective, safe_fields

    public = {key: row.get(key) for key in (
        "run_id", "root_run_id", "parent_run_id", "generation", "state_version", "status", "source",
        "created_at", "updated_at", "cancel_requested", "last_seq", "event_floor", "latest",
        "latest_run_id", "checkpoint_seq", "control_seq", "candidate_digest",
    )}
    request = row["request"]
    summary = safe_fields(row["summary"] or {})
    public.update(repo_alias=request.get("repo_alias"), summary=summary,
                  effective=safe_effective(request.get("_effective", {})),
                  limit_reason=_limit_reason(row, db),
                  budget=safe_budget(row["budget"] or {}), stop_reason=code(row["stop_reason"]),
                  reason=code(row["reason"]), verification=summary.get("verification"),
                  artifact=summary.get("artifact"), accepted=summary.get("accepted"),
                  operation=safe_fields(row["operation"]) if row["operation"] else None)
    actions = []
    if row["latest"]:
        if row["status"] in {"running", "waiting_approval", "finalizing"}:
            actions.append("cancel")
        if row["status"] == "waiting_approval":
            actions.append("decide")
        if row["status"] == "needs_reconciliation":
            actions.append("resolve")
        if row["status"] == "interrupted" and not row["cancel_requested"]:
            actions.append("resume")
        # 文件发布后、登记前退出时，公开记录可能还没有 artifact。
        # 补交付仍会在根锁内复核终态快照、尝试、候选和产物字节。
        unregistered = (public["artifact"] is None and row["checkpoint_seq"] > 0
                        and row["candidate_digest"] is not None)
        if (row["status"] == "finished" and not row["cancel_requested"]
                and (public["artifact"] == "failed" or unregistered)):
            actions.append("finalize")
    public["allowed_actions"] = actions
    return public


def conflict(row: dict, detail: str = "运行状态已变化，请刷新") -> StoreError:
    return StoreError(409, detail, _summary(row))


def attempt(db: sqlite3.Connection, run_id: str, owner_id: str | None = None, *,
            generation: int | None = None, state_version: int | None = None, latest: bool = False) -> dict:
    source = db.execute(
        "SELECT c.*, (SELECT run_id FROM run_control WHERE root_run_id=c.root_run_id "
        "ORDER BY generation DESC LIMIT 1) AS latest_run_id FROM run_control c WHERE run_id=?", (run_id,),
    ).fetchone()
    if not source or (owner_id is not None and owner_id != source["owner_id"]):
        raise StoreError(404, "没有此运行记录")
    row = dict(source)
    row["latest"] = row["latest_run_id"] == run_id
    row["cancel_requested"] = bool(row["cancel_requested"])
    for key in ("request", "operation", "summary", "budget"):
        data = row.pop(key + "_json")
        row[key] = json.loads(data) if data else None
    if ((latest or generation is not None) and not row["latest"]
            or generation is not None and row["generation"] != generation
            or state_version is not None and row["state_version"] != state_version):
        raise conflict(row)
    return row


def append_event(db: sqlite3.Connection, run_id: str, name: str, payload: dict, *,
                 command_id: str | None = None, step: int = 0) -> int:
    if command_id is not None:
        prior = db.execute("SELECT seq FROM run_events WHERE run_id=? AND command_id=?",
                           (run_id, command_id)).fetchone()
        if prior:
            return prior["seq"]
    db.execute("UPDATE run_control SET last_seq=last_seq+1 WHERE run_id=?", (run_id,))
    seq = db.execute("SELECT last_seq FROM run_control WHERE run_id=?", (run_id,)).fetchone()[0]
    db.execute("INSERT INTO run_events(run_id,seq,timestamp,event_type,step,payload_json,command_id) "
               "VALUES(?,?,?,?,?,?,?)", (run_id, seq, now(), name, step, encode(payload), command_id))
    return seq


def _capacity(db: sqlite3.Connection, maximum: int) -> None:
    if db.execute("SELECT COUNT(*) FROM run_control WHERE status IN (?,?,?,?)", ACTIVE).fetchone()[0] >= maximum:
        raise StoreError(429, "活跃任务数已达服务上限")


def _insert(db: sqlite3.Connection, owner: str, run_id: str, key: str | None, fingerprint: str | None,
            request: dict, config_digest: str, parent: dict | None = None) -> dict:
    created = now()
    root = parent["root_run_id"] if parent else run_id
    generation = parent["generation"] + 1 if parent else 1
    try:
        db.execute(
            "INSERT INTO run_control(run_id,root_run_id,parent_run_id,owner_id,generation,status,idempotency_key,"
            "fingerprint,request_json,config_digest,created_at,updated_at,heartbeat,operation_json,control_seq,"
            "budget_json) VALUES(?,?,?,?,?,'running',?,?,?,?,?,?,?,?,?,?)",
            (run_id, root, parent["run_id"] if parent else None, owner, generation, key, fingerprint,
             encode(request), config_digest, created, created, time.time(),
             encode(parent["operation"]) if parent and parent["operation"] else None,
             parent["control_seq"] if parent else 0, encode(parent["budget"]) if parent and parent["budget"] else None),
        )
    except sqlite3.IntegrityError as exc:
        raise StoreError(409, "该任务已经受理或有活跃执行者") from exc
    append_event(db, run_id, "run_accepted", {"generation": generation, "status": "running", "state_version": 1})
    return {**attempt(db, run_id), "replayed": False}


def _close_requests(db: sqlite3.Connection, row: dict, fields: dict) -> None:
    """与 BudgetLedger 的恢复规则一致。保留已发送风险，撤销从未发出的预占。"""
    root = row["root_run_id"]
    released = db.execute(
        "SELECT COALESCE(SUM(reserve_usd),0) FROM run_usage WHERE root_run_id=? AND phase='reserved' AND sent=0",
        (root,),
    ).fetchone()[0]
    db.execute("UPDATE run_usage SET phase=CASE WHEN sent=1 THEN 'unknown' ELSE 'released' END "
               "WHERE root_run_id=? AND phase IN ('reserved','sent')", (root,))
    unknown = list(db.execute("SELECT request_id,reserve_usd FROM run_usage WHERE root_run_id=? AND phase='unknown' "
                              "ORDER BY rowid", (root,)))
    if not unknown and not released:
        return
    budget = json.loads(fields["budget_json"]) if "budget_json" in fields else dict(row["budget"] or {})
    # 已结算但供应方没有上报用量时，预算还包括这部分风险，不能只累加 unknown 的预占。
    hold = max(budget.get("reserved_cost_usd", 0) - released, sum(r["reserve_usd"] for r in unknown))
    budget.update(unknown_requests=len(unknown), unknown_request_ids=[r["request_id"] for r in unknown],
                  reserved_cost_usd=round(hold, 8))
    fields["budget_json"] = encode(budget)
    summary = json.loads(fields["summary_json"]) if "summary_json" in fields else row["summary"] or {}
    fields["summary_json"] = encode({**summary, "budget": budget})


def _change(db: sqlite3.Connection, row: dict, status: str, event: str, *,
            extra: dict | None = None, command_id: str | None = None, **fields: Any) -> dict:
    if status != row["status"] and status not in _PHASES.get(row["status"], ()):
        raise conflict(row, "当前状态不允许此操作")
    if status not in ACTIVE and row["status"] in ACTIVE:
        _close_requests(db, row, fields)
    changes = {"status": status, "state_version": row["state_version"] + 1, "updated_at": now(), **fields}
    updates = ",".join(f"{field}=?" for field in changes)
    updated = db.execute(
        f"UPDATE run_control SET {updates} WHERE run_id=? AND generation=? AND state_version=?",
        (*changes.values(), row["run_id"], row["generation"], row["state_version"]),
    )
    if updated.rowcount != 1:
        raise conflict(row)
    if status not in {"running", "waiting_approval"}:
        db.execute("UPDATE approvals SET status='invalidated' WHERE run_id=? AND status IN ('pending','approved')",
                   (row["run_id"],))
        db.execute("UPDATE run_commands SET status='invalidated' WHERE run_id=? AND status='issued' "
                   "AND kind IN ('approved','denied','expired')", (row["run_id"],))
    if status in TERMINAL:
        # 取消和终止是控制面动作。进入实际终态时与记录结果一起确认，不依赖下一次模型调用。
        db.execute("UPDATE run_commands SET status='consumed' WHERE root_run_id=? AND status='issued' "
                   "AND kind IN ('cancel','terminate')", (row["root_run_id"],))
        db.execute("UPDATE run_commands SET status='invalidated' WHERE root_run_id=? AND status='issued' "
                   "AND kind IN ('retry','discard')", (row["root_run_id"],))
    append_event(db, row["run_id"], event, {
        "status": status, "generation": row["generation"], "state_version": changes["state_version"], **(extra or {}),
    }, command_id=command_id)
    return attempt(db, row["run_id"])


def _command(db: sqlite3.Connection, row: dict, kind: str) -> tuple[int, str]:
    seq = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM run_commands WHERE root_run_id=?",
                     (row["root_run_id"],)).fetchone()[0]
    identifier = uuid4().hex
    db.execute("INSERT INTO run_commands VALUES(?,?,?,?,?,?,?)",
               (row["root_run_id"], seq, row["run_id"], identifier, kind, "issued", now()))
    return seq, identifier


def _approval(db: sqlite3.Connection, run_id: str, approval_id: str) -> dict:
    record = db.execute("SELECT a.*,c.kind AS decision FROM approvals a "
                        "LEFT JOIN run_commands c ON c.run_id=a.run_id AND c.seq=a.seq "
                        "WHERE a.run_id=? AND a.approval_id=?", (run_id, approval_id)).fetchone()
    if not record:
        raise StoreError(404, "没有此审批")
    data = dict(record)
    data["action"] = json.loads(data.pop("action_json"))
    return data


def _decision(db: sqlite3.Connection, run: dict, approval: dict, status: str) -> dict:
    aid = approval["approval_id"]
    if run["status"] != "waiting_approval" or approval["status"] != "pending" or run["cancel_requested"]:
        raise conflict(run, "审批已处理、失效或运行已取消")
    seq, cmd = _command(db, run, status)
    db.execute("UPDATE approvals SET status=?,seq=? WHERE run_id=? AND approval_id=?",
               (status, seq, run["run_id"], aid))
    updated = _change(db, run, "running", "approval_decided", command_id=cmd,
                      extra={"approval_id": aid, "decision": status, "seq": seq})
    updated["approval"] = _approval(db, run["run_id"], aid)
    return updated


def _consume(db: sqlite3.Connection, run: dict, seq: int) -> None:
    if seq <= run["control_seq"]:
        return
    if not db.execute("SELECT 1 FROM run_commands WHERE root_run_id=? AND seq=?",
                      (run["root_run_id"], seq)).fetchone():
        raise conflict(run, "控制指令尚未持久化")
    db.execute("UPDATE approvals SET status='consumed' WHERE run_id=? AND seq>0 AND seq<=? "
               "AND status IN ('started','denied','expired')", (run["run_id"], seq))
    db.execute("UPDATE approvals SET status='expired' WHERE run_id=? AND seq>0 AND seq<=? "
               "AND status='approved' AND expires_at<=?", (run["run_id"], seq, time.time()))
    if db.execute("SELECT 1 FROM approvals WHERE run_id=? AND seq>0 AND seq<=? AND status='approved'",
                  (run["run_id"], seq)).fetchone():
        raise conflict(run, "已批准的动作尚未开始，不能提前确认消费")
    db.execute("UPDATE run_commands SET status='consumed' WHERE root_run_id=? AND seq<=? AND status<>'invalidated'",
               (run["root_run_id"], seq))
    op = run["operation"] or {}
    if op.get("decision") in {"retry", "discard"} and op.get("seq", seq + 1) <= seq:
        db.execute("UPDATE run_control SET operation_json=NULL WHERE run_id=?", (run["run_id"],))
    db.execute("UPDATE run_control SET control_seq=? WHERE run_id=?", (seq, run["run_id"]))


def _legacy(record: sqlite3.Row) -> dict:
    from .projection import code

    uid = record["run_id"]
    return dict(run_id=uid, root_run_id=uid, parent_run_id=None, source="v1", generation=1, latest=True,
                latest_run_id=uid, status=record["status"], stop_reason=code(record["stop_reason"]),
                limit_reason=LimitReason.STEP_LIMIT if record["stop_reason"] == StopReason.MAX_STEPS else None,
                created_at=record["created_at"], updated_at=record["finished_at"] or record["created_at"],
                state_version=0, last_seq=0, event_floor=0, checkpoint_seq=0, control_seq=0,
                allowed_actions=[], repo_alias=None, artifact=None, verification=None, summary={}, effective={},
                budget=dict(steps_used=record["steps_used"], total_tokens=record["total_tokens"],
                            total_cost_usd=record["cost_usd"], physical_requests_complete=False))


def _public_approval(approval: dict) -> dict:
    from .projection import safe_fields

    action = approval["action"]
    public = safe_fields(action)
    arguments = {}
    for key, value in action.get("arguments", {}).items():
        if key in {"timeout_sec", "timeout_retries", "dependency_baseline", "original_tests"}:
            if isinstance(value, (int, float)):
                arguments[key] = value
        elif key in {"targets", "target", "path", "command", "keyword"}:
            # 仅显示相对目标和已归一化的命令名称，绝对路径和自由文本不进入网页。
            values = value if isinstance(value, list) else [value]
            if all(isinstance(item, str) and len(item) <= 512 and not item.startswith(("/", "\\"))
                   and ".." not in item and re.fullmatch(r"[\w.\-/\[\]]+(?:::[\w.\-\[\]]+)*", item)
                   for item in values):
                arguments[key] = value
    return {**approval, "action": {**public, "arguments": arguments}}


class ManagedStoreMixin:
    db_path: Path
    legacy_owner: str | None

    async def migrate(self, legacy_sql: str) -> None:
        await asyncio.to_thread(_upgrade, self.db_path, legacy_sql)

    def _transaction(self, fn: Callable[[sqlite3.Connection], T], writing: bool = True) -> T:
        with closing(sqlite3.connect(self.db_path, timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if not writing:
                db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
            try:
                value = fn(db)
                db.commit()
                return value
            except BaseException:
                db.rollback()
                raise

    async def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        # 取消协程不会取消 SQLite 工作线程，等待提交或回滚后才允许释放上层锁。
        work = asyncio.create_task(asyncio.to_thread(self._transaction, fn))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await work
            raise

    async def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.to_thread(self.read_now, fn)

    def read_now(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """供已经在工作线程中的最终授权检查使用。每次都读取新的只读事务快照。"""
        return self._transaction(fn, False)

    async def get_attempt(self, owner_id: str, run_id: str) -> dict:
        return await self.read(lambda db: attempt(db, run_id, owner_id))

    async def list_managed(self, owner_id: str, *, limit: int = 20) -> list[dict]:
        limit = min(100, max(1, limit))

        def listing(db):
            rows = db.execute(
                "SELECT run_id FROM run_control AS c WHERE owner_id=? AND NOT EXISTS "
                "(SELECT 1 FROM run_control WHERE root_run_id=c.root_run_id AND generation>c.generation) "
                "ORDER BY created_at DESC LIMIT ?", (owner_id, limit),
            )
            result = [_summary(attempt(db, item["run_id"], owner_id), db) for item in rows]
            if owner_id == self.legacy_owner:
                result.extend(_legacy(item) for item in db.execute(
                    "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,),
                ))
            return sorted(result, key=lambda item: item["created_at"], reverse=True)[:limit]

        return await self.read(listing)

    async def detail(self, owner_id: str, run_id: str) -> dict:
        def detail(db):
            if owner_id == self.legacy_owner:
                legacy = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
                if legacy:
                    view = _legacy(legacy)
                    return dict(view, attempts=[view], nodes=[], usage=[], artifacts=[], approvals=[],
                                approval=None, evidence=[], operation=None)
            row = attempt(db, run_id, owner_id)
            result = _summary(row, db)
            root = row["root_run_id"]
            result["attempts"] = [
                _summary(attempt(db, item[0], owner_id), db) for item in db.execute(
                    "SELECT run_id FROM run_control WHERE root_run_id=? AND owner_id=? ORDER BY generation",
                    (root, owner_id),
                )
            ]
            result["approvals"] = [
                _public_approval(_approval(db, run_id, item[0])) for item in db.execute(
                    "SELECT approval_id FROM approvals WHERE run_id=? ORDER BY rowid", (run_id,),
                )
            ]
            result["approval"] = next((item for item in result["approvals"] if item["status"] == "pending"), None)
            result["artifacts"] = [dict(item) for item in db.execute(
                "SELECT artifact_id,kind,sha256,candidate_digest,size FROM run_artifacts WHERE run_id=? ORDER BY kind",
                (run_id,),
            )]
            # 续跑可以直接复用前一代已完成的节点。只展示当前代及以前的最近一次实际状态。
            nodes = {}
            for item in db.execute(
                "SELECT n.*,c.generation FROM run_nodes n JOIN run_control c USING(run_id) "
                "WHERE c.root_run_id=? AND c.generation<=? ORDER BY c.generation,n.rowid",
                (root, row["generation"]),
            ):
                node = dict(item)
                extra = node.pop("detail_json")
                nodes[node["node_id"]] = {**(json.loads(extra) if extra else {}), **node}
            if "main" in nodes:
                finished = nodes.get("explorer", {}).get("status") == "explorer_finished"
                nodes["main"].setdefault("depends_on", ["explorer"] if finished else [])
            result["nodes"] = list(nodes.values())
            result["usage"] = []
            for item in db.execute("SELECT u.* FROM run_usage u JOIN run_control c USING(run_id) "
                                   "WHERE u.root_run_id=? AND c.generation<=? ORDER BY u.rowid",
                                   (root, row["generation"])):
                info = dict(item)
                usage = info.pop("usage_json")
                result["usage"].append({**info, "sent": bool(info["sent"]), "usage": json.loads(usage) if usage else None})
            result["evidence"] = [json.loads(item[0]) for item in db.execute(
                "SELECT evidence_json FROM verification_results WHERE run_id=? ORDER BY revision", (run_id,),
            )]
            if result["evidence"] and "changes" in result["evidence"][-1]:
                result["changes"] = result["evidence"][-1]["changes"]
            requested = result["effective"].get("model")
            served = [(item["usage"] or {}).get("served_model") for item in result["usage"]
                      if item["phase"] == "settled"]
            result["model_check"] = dict(
                requested_model=requested, served_models=sorted({m for m in served if m}),
                mismatches=sum(m != requested for m in served if m and requested),
                unknown=sum(not m or not requested for m in served),
            )
            applied = db.execute(
                "SELECT payload_json,timestamp FROM run_events WHERE run_id=? AND event_type='apply_result' "
                "ORDER BY seq DESC LIMIT 1", (run_id,),
            ).fetchone()
            if applied:
                info = json.loads(applied[0])
                if (info.get("result") in {"written", "after", "mixed", "drift", "needs_review", "expired"}
                        and any(item["artifact_id"] == info.get("artifact_id") for item in result["artifacts"])):
                    result["apply_result"] = dict(artifact_id=info["artifact_id"], result=info["result"],
                                                  timestamp=applied[1])
            from .projection import mcp_detail
            result["mcp_servers"] = mcp_detail(db, row)
            memory = db.execute("SELECT detail_json FROM run_memory WHERE run_id=?", (run_id,)).fetchone()
            result["memory"] = json.loads(memory[0]) if memory else None
            result["trace_incomplete"] = bool(db.execute(
                "SELECT 1 FROM projection_offsets WHERE run_id=? AND incomplete=1", (run_id,),
            ).fetchone())
            return result

        return await self.read(detail)

    async def events(self, owner_id: str, run_id: str, *, after: int = 0, limit: int = 256) -> list[dict]:
        def page(db):
            row = attempt(db, run_id, owner_id)
            if after < row["event_floor"]:
                raise StoreError(410, "已清理早期事件，请重新载入运行详情", _summary(row))
            if after > row["last_seq"]:
                raise conflict(row, "事件游标超过当前进度")
            result = []
            for item in db.execute("SELECT run_id,seq,event_type,step,timestamp,source,payload_json FROM run_events "
                                   "WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                                   (run_id, after, max(1, min(512, limit)))):
                event = dict(item)
                event["payload"] = json.loads(event.pop("payload_json"))
                result.append(event)
            return result

        return await self.read(page)

    async def trim_events(self, owner_id: str, run_id: str, *, through: int) -> int:
        """仅清理不可续跑的已结束尝试。事件序号永不重用。"""
        def trim(db):
            row = attempt(db, run_id, owner_id)
            if row["status"] not in TERMINAL or not row["event_floor"] <= through <= row["last_seq"]:
                raise conflict(row, "只能清理已结束尝试的历史事件")
            deleted = db.execute("DELETE FROM run_events WHERE run_id=? AND seq<=?", (run_id, through))
            db.execute("UPDATE run_control SET event_floor=? WHERE run_id=?", (through, run_id))
            return deleted.rowcount

        return await self.write(trim)

    async def sync_checkpoint(self, run_id: str, generation: int, snapshot) -> None:
        from .projection import (
            checkpoint_changes, code, record_usage, record_verification, safe_budget, safe_fields, safe_requirements,
        )

        def sync(db):
            row = attempt(db, run_id, generation=generation)
            if (snapshot.root_run_id != row["root_run_id"] or snapshot.run_id != run_id
                    or snapshot.sequence < row["checkpoint_seq"]):
                raise conflict(row, "快照与执行尝试不一致或进度过旧")
            if snapshot.sequence == row["checkpoint_seq"]:
                return
            _consume(db, row, snapshot.control_seq)
            for record in snapshot.ledger.get("records", ()):
                record_usage(db, row, record, checkpoint=True)
            state = snapshot.cursor.closeout
            if state:
                raw = state.model_dump(mode="json")
                evidence = safe_fields(raw)
                evidence["changes"] = checkpoint_changes(snapshot, state.revision)
                evidence.update(accepted=state.accepted, acceptance_reason=code(state.acceptance_reason),
                                requirements=safe_requirements(raw["evidence"]))
                public = {}
                for purpose, value in snapshot.cursor.confirmed_public.items():
                    if code(purpose) and value.candidate_digest == state.candidate_digest:
                        public[purpose] = safe_fields(value.model_dump(mode="json", exclude={"output"}))
                if public:
                    evidence["public_checks"] = public
                record_verification(db, run_id, evidence)
            budget = safe_budget(snapshot.budget.model_dump(mode="json"))
            if snapshot.cursor.limit_reason:
                summary = {**(row["summary"] or {}), "limit_reason": snapshot.cursor.limit_reason}
                db.execute("UPDATE run_control SET summary_json=? WHERE run_id=?", (encode(summary), run_id))
            db.execute("UPDATE run_control SET checkpoint_seq=?,budget_json=? WHERE run_id=?",
                       (snapshot.sequence, encode(budget), run_id))

        await self.write(sync)

    async def lookup(self, owner_id: str, key: str, fingerprint: str) -> dict | None:
        return await self.read(lambda db: _lookup(db, owner_id, key, fingerprint))

    async def create_attempt(self, owner_id: str, run_id: str, *, key: str, fingerprint: str, request: dict,
                             config_digest: str, max_active: int) -> tuple[dict, bool]:
        def create(db):
            prior = _lookup(db, owner_id, key, fingerprint)
            if prior:
                return prior, False
            _capacity(db, max_active)
            return _insert(db, owner_id, run_id, key, fingerprint, request, config_digest), True

        return await self.write(create)

    async def resume_attempt(self, owner_id: str, parent_run_id: str, new_run_id: str, *, state_version: int,
                             max_active: int, key: str | None = None, fingerprint: str | None = None) -> dict:
        def resume(db):
            prior = _lookup(db, owner_id, key, fingerprint)
            if prior:
                if prior["parent_run_id"] != parent_run_id:
                    raise conflict(prior)
                return prior
            parent = attempt(db, parent_run_id, owner_id, state_version=state_version, latest=True)
            if parent["cancel_requested"] or parent["status"] != "interrupted":
                raise conflict(parent, "只能续跑未被取消的已中断任务")
            _capacity(db, max_active)
            return _insert(db, owner_id, new_run_id, key, fingerprint, parent["request"],
                           parent["config_digest"], parent)

        return await self.write(resume)

    async def active_attempts(self) -> list[dict]:
        return await self.read(lambda db: [
            attempt(db, row[0]) for row in db.execute("SELECT run_id FROM run_control WHERE status IN (?,?,?,?)", ACTIVE)
        ])

    async def heartbeat(self, run_id: str, generation: int) -> dict:
        def beat(db):
            row = attempt(db, run_id, generation=generation)
            if row["status"] in ACTIVE:
                db.execute("UPDATE run_control SET heartbeat=? WHERE run_id=?", (time.time(), run_id))
            return attempt(db, run_id)

        return await self.write(beat)

    async def transition(self, run_id: str, generation: int, status: str, *, state_version: int | None = None,
                         summary: dict | None = None, stop_reason: str | None = None,
                         reason: str | None = None, operation: dict | None = None) -> dict:
        def change(db):
            row = attempt(db, run_id, generation=generation, state_version=state_version)
            fields = {}
            if summary is not None:
                fields["summary_json"] = encode(summary)
                if summary.get("budget") is not None:
                    fields["budget_json"] = encode(summary["budget"])
                if summary.get("candidate_digest"):
                    fields["candidate_digest"] = summary["candidate_digest"]
            if stop_reason is not None:
                fields["stop_reason"] = stop_reason
            if reason is not None:
                fields["reason"] = reason
            if operation is not None:
                fields["operation_json"] = encode(operation)
            if status == "cancelled":
                fields["cancel_requested"] = 1
            return _change(db, row, status, "run_terminal" if status not in ACTIVE else "control_state", **fields)

        return await self.write(change)

    async def cancel(self, owner_id: str, run_id: str, *, state_version: int | None = None) -> dict:
        def cancel(db):
            row = attempt(db, run_id, owner_id, latest=True)
            if row["cancel_requested"] or row["status"] in TERMINAL:
                return row
            if state_version is not None and row["state_version"] != state_version:
                raise conflict(row)
            seq, command = _command(db, row, "cancel")
            status = "cancelling" if row["status"] in ACTIVE else "cancelled"
            return _change(db, row, status, "cancel_requested", cancel_requested=1,
                           command_id=command, extra={"seq": seq})

        return await self.write(cancel)

    async def resolve(self, owner_id: str, run_id: str, op_id: str, *, generation: int, state_version: int,
                      decision: str) -> dict:
        def resolve(db):
            row = attempt(db, run_id, owner_id, generation=generation, state_version=state_version)
            op = row["operation"] or {}
            if row["status"] != "needs_reconciliation" or op.get("id") != op_id:
                raise conflict(row)
            if not (decision == "terminate" or decision == "retry" and op.get("kind") == "model"
                    or decision == "discard" and op.get("kind") == "test"):
                raise conflict(row, "该操作不可按此方式核对")
            seq, command = _command(db, row, decision)
            stop = decision == "terminate"
            return _change(db, row, "cancelled" if stop else "interrupted", "operation_resolved",
                           cancel_requested=int(stop), operation_json=encode({**op, "decision": decision, "seq": seq}),
                           command_id=command, extra={"seq": seq, "decision": decision})

        return await self.write(resolve)

    async def create_approval(self, run_id: str, generation: int, *, approval_id: str, action: dict,
                              expires_at: float) -> dict:
        def create(db):
            run = attempt(db, run_id, generation=generation)
            if run["status"] != "running" or run["cancel_requested"]:
                raise conflict(run)
            if not action.get("digest") or not time.time() < expires_at < float("inf"):
                raise conflict(run, "审批缺少有效期或动作摘要")
            try:
                db.execute("INSERT INTO approvals(run_id,approval_id,generation,status,action_json,digest,expires_at)"
                           " VALUES(?,?,?,'pending',?,?,?)",
                           (run_id, approval_id, generation, encode(action), action["digest"], expires_at))
            except sqlite3.IntegrityError as exc:
                raise conflict(run, "审批标识重复或仍有未决审批") from exc
            run = _change(db, run, "waiting_approval", "approval_requested",
                          extra={"approval_id": approval_id, "expires_at": expires_at})
            run["approval"] = _approval(db, run_id, approval_id)
            return run

        return await self.write(create)

    async def get_approval(self, owner_id: str, run_id: str, approval_id: str) -> dict:
        def get(db):
            run = attempt(db, run_id, owner_id)
            return {**_approval(db, run_id, approval_id), "state_version": run["state_version"]}

        return await self.read(get)

    async def decide_approval(self, owner_id: str, run_id: str, approval_id: str, *, generation: int,
                              state_version: int, allow: bool) -> dict:
        def decide(db):
            run = attempt(db, run_id, owner_id, generation=generation, state_version=state_version)
            item = _approval(db, run_id, approval_id)
            if item["expires_at"] <= time.time():
                expired = _decision(db, run, item, "expired")
                return conflict(expired, "审批已到期")
            return _decision(db, run, item, "approved" if allow else "denied")

        result = await self.write(decide)
        if isinstance(result, StoreError):
            raise result
        return result

    async def expire_approval(self, run_id: str, generation: int, approval_id: str) -> dict:
        def expire(db):
            run = attempt(db, run_id, generation=generation)
            item = _approval(db, run_id, approval_id)
            if item["expires_at"] > time.time():
                raise conflict(run, "审批尚未到期")
            if item["status"] == "approved" and run["status"] == "running":
                db.execute("UPDATE approvals SET status='expired' WHERE run_id=? AND approval_id=?",
                           (run_id, approval_id))
                run = _change(db, run, "running", "approval_expired",
                              extra={"approval_id": approval_id, "seq": item["seq"]})
                run["approval"] = _approval(db, run_id, approval_id)
                return run
            return _decision(db, run, item, "expired")

        return await self.write(expire)

    def claim_action(self, run_id: str, generation: int, *, approval_id: str | None, digest: str) -> None:
        """动作即将开始时的同步条件更新。通过之前外层不能把动作交给执行器。"""
        def claim(db):
            run = attempt(db, run_id, generation=generation)
            if run["status"] != "running" or run["cancel_requested"]:
                raise conflict(run, "运行已取消或不再具备执行资格")
            if approval_id is None:
                return
            approval = _approval(db, run_id, approval_id)
            if (approval["status"] != "approved" or approval["generation"] != generation
                    or approval["digest"] != digest):
                raise conflict(run, "审批已失效、已消费或操作参数不一致")
            if approval["expires_at"] <= time.time():
                db.execute("UPDATE approvals SET status='expired' WHERE run_id=? AND approval_id=?",
                           (run_id, approval_id))
                run = _change(db, run, "running", "approval_expired",
                              extra={"approval_id": approval_id, "seq": approval["seq"]})
                return conflict(run, "审批已到期")
            db.execute("UPDATE approvals SET status='started' WHERE run_id=? AND approval_id=?",
                       (run_id, approval_id))
            db.execute("UPDATE run_commands SET status='started' WHERE root_run_id=? AND seq=?",
                       (run["root_run_id"], approval["seq"]))
            append_event(db, run_id, "approval_started", {"approval_id": approval_id, "seq": approval["seq"]})

        result = self._transaction(claim)
        if isinstance(result, StoreError):
            raise result

    def confirm_control(self, run_id: str, generation: int, seq: int) -> None:
        self._transaction(lambda db: _consume(db, attempt(db, run_id, generation=generation), seq))

    async def register_artifacts(self, run_id: str, generation: int, *, candidate_digest: str,
                                 artifacts: list[dict]) -> list[dict]:
        def register(db):
            row = attempt(db, run_id, generation=generation)
            if row["status"] not in {"finished", "finalizing"} or row["cancel_requested"]:
                raise conflict(row, "只能为正在交付或已结束的候选版本登记产物")
            if not re.fullmatch(r"[0-9a-f]{64}", candidate_digest):
                raise conflict(row, "缺少合法的候选摘要")
            if row["candidate_digest"] not in {None, candidate_digest}:
                raise conflict(row, "候选版本已变化")
            kinds = {source["kind"] for source in artifacts}
            if len(kinds) != len(artifacts) or kinds & {"patch", "manifest"} and not {"patch", "manifest"} <= kinds:
                raise conflict(row, "补丁和清单必须成对登记且每类文件只能登记一次")
            if not artifacts and db.execute("SELECT 1 FROM run_artifacts WHERE run_id=?", (run_id,)).fetchone():
                raise conflict(row, "无改动状态与已有交付登记不符")
            result = []
            inserted = False
            for source in artifacts:
                kind, path, digest = source["kind"], source["relative_path"], source["sha256"]
                rel = PurePosixPath(path)
                if (kind not in {"patch", "manifest", "diff", "verification"} or rel.is_absolute()
                        or not rel.parts or rel.parts[0] != row["root_run_id"] or ".." in rel.parts
                        or rel.as_posix() != path or "\\" in path or ":" in path
                        or source.get("candidate_digest", candidate_digest) != candidate_digest
                        or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                    raise conflict(row, "产物位置、种类或摘要不合法")
                key = sha256(encode([run_id, kind, digest]).encode()).hexdigest()[:32]
                existing = db.execute("SELECT * FROM run_artifacts WHERE run_id=? AND kind=?",
                                      (run_id, kind)).fetchone()
                if existing:
                    if (existing["relative_path"], existing["sha256"], existing["candidate_digest"]) != (
                        path, digest, candidate_digest,
                    ):
                        raise conflict(row, "不可变交付与已有登记不一致")
                    result.append(dict(existing))
                    continue
                db.execute("INSERT INTO run_artifacts VALUES(?,?,?,?,?,?,?)",
                           (run_id, key, kind, digest, path, candidate_digest, source.get("size")))
                inserted = True
                result.append({**source, "artifact_id": key, "run_id": run_id, "candidate_digest": candidate_digest})
                append_event(db, run_id, "artifact_registered", {"artifact_id": key, "kind": kind, "sha256": digest})
            summary = row["summary"] or {}
            status = "ready" if "patch" in kinds else "no_changes" if not artifacts else summary.get("artifact")
            if row["status"] == "finished" and (inserted or status != summary.get("artifact")):
                _change(db, row, "finished", "delivery_updated", candidate_digest=candidate_digest,
                        summary_json=encode({**summary, "artifact": status, "candidate_digest": candidate_digest}),
                        extra={"artifact": status})
            else:
                db.execute("UPDATE run_control SET candidate_digest=? WHERE run_id=?", (candidate_digest, run_id))
            return result

        return await self.write(register)

    async def get_artifact(self, owner_id: str, run_id: str, artifact_id: str) -> dict:
        def get(db):
            attempt(db, run_id, owner_id)
            artifact = db.execute("SELECT * FROM run_artifacts WHERE run_id=? AND artifact_id=?",
                                  (run_id, artifact_id)).fetchone()
            if artifact is None:
                raise StoreError(404, "没有此产物")
            return dict(artifact)

        return await self.read(get)

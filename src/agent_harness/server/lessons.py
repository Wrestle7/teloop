"""只从当前所有者的公开失败证据生成候选。没有接收用户粘贴的轨迹或任意经验正文的接口。"""
from __future__ import annotations

from hashlib import sha256
import json
import re
import sqlite3
from typing import Literal
import unicodedata
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from agent_harness.memory.store import FailureLesson, reviewed_lesson
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.server.managed_store import StoreError, TERMINAL, attempt, encode, now
from agent_harness.tools.permissions import PYTEST_SCOPES


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Review(Proposal):
    action: Literal["approve", "reject", "disable"]
    version: StrictInt = Field(ge=1)


def task_digest(task: str) -> str:
    normalized = " ".join(unicodedata.normalize("NFKC", task).casefold().split())
    return sha256(normalized.encode("utf8")).hexdigest()


def _scope(row: dict) -> str:
    config = row["request"]
    identity = config.get("_repo_identity")
    if not identity or not config.get("repo_alias"):
        raise StoreError(422, "缺少任务创建时的仓库绑定")
    return manifest_digest({"repo": identity, "alias": config["repo_alias"]})


_PRIVATE = re.compile(
    r"secret|credential|passwd|password|prompt|token|hidden|reference|api_?key|bearer|sk[-_]|[a-f0-9]{16}"
    r"|ignore[_-]?(previous|all)|system[_-]?message|assistant[_-]?message", re.I,
)


def _identifier(value: str, *, test: bool = False) -> bool:
    """只允许受限的标识符。参数、任意描述、路径和代码均不作为核验名。"""
    pattern = r"test_[a-z][a-z0-9_]{0,64}" if test else r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}"
    return isinstance(value, str) and bool(re.fullmatch(pattern, value)) and not _PRIVATE.search(value)


def _failed_checks(record: dict, digest: str, request: dict) -> list[dict]:
    expected = {entry["id"]: set(entry["tests"]) for entry in (request.get("closeout") or {}).get("requirements", [])
                if isinstance(entry, dict) and _identifier(entry.get("id")) and entry.get("tests")}
    checks = []
    for key, item in record.get("requirements", {}).items():
        if (key not in expected or item.get("status") != "failed" or item.get("reason") != "assertion"
                or item.get("candidate_digest") != digest):
            continue
        for check in item.get("checks", ()):
            node = check.get("node")
            if check.get("reason") != "failed" or node not in expected[key]:
                continue
            name = node.partition("::")[2]
            if not _identifier(name, test=True):
                continue
            checks.append(dict(id=key, name=name, observed=check.get("observed_count", 0),
                               expected=check.get("expected_count", 0)))
    return checks


def _public_failure(db: sqlite3.Connection, row: dict) -> dict:
    """仅准入已执行且有明确断言失败的公开验收。未知、拒绝、超时和隐藏终验均不计入。"""
    if (row["source"] != "v2" or row["status"] not in TERMINAL or not row["latest"]
            or not row["request"].get("task", "").strip() or row["request"].get("blind")):
        raise StoreError(422, "仅可提取已结束、有来源的非盲测任务")
    fallback = None
    for revision, digest, payload in db.execute(
        "SELECT revision,candidate_digest,evidence_json FROM verification_results "
        "WHERE run_id=? ORDER BY revision DESC", (row["run_id"],),
    ):
        if not digest or not re.fullmatch("[a-f0-9]{64}", digest):
            continue
        record = json.loads(payload)
        changes = record.get("changes", {})
        files = []
        if changes.get("candidate_digest") == digest and changes.get("revision") == revision:
            for change in changes.get("files", []):
                name = change["path"].rpartition("/")[2]
                if name.endswith(".py") and _identifier(name[:-3]) and not change.get("test"):
                    files.append(name)
        context = dict(revision=revision, digest=digest, files=files[:4])
        if checks := _failed_checks(record, digest, row["request"]):
            return dict(context, kind="requirement", checks=checks[:4], purpose="requirement_coverage")
        for purpose, check in record.get("public_checks", {}).items():
            if (purpose in PYTEST_SCOPES and check.get("passed") is False
                    and check.get("reason") == "pytest_failed" and check.get("exit_code") == 1
                    and check.get("attempts", 0) > 0 and check.get("candidate_digest") == digest):
                fallback = fallback or dict(context, kind="public", purpose=purpose)
    if fallback:
        return fallback
    raise StoreError(422, "没有可核实的公开断言失败，无法提炼经验")


def _draft(db: sqlite3.Connection, row: dict) -> dict:
    evidence = _public_failure(db, row)
    version, purpose = evidence["revision"], evidence["purpose"]
    facts = [f"第 {version} 版，公开检查 {purpose} 出现断言失败", f"失败候选摘要 {evidence['digest']}"]
    final = row.get("candidate_digest")
    if final and re.fullmatch("[a-f0-9]{64}", final):
        facts.append("终态候选与失败版本一致" if final == evidence["digest"] else f"终态已更换候选，摘要 {final}")
    else:
        facts.append("未确认最终交付版本")
    if evidence["files"]:
        facts.append("失败版本涉及实现文件 " + "、".join(evidence["files"]))
    if evidence["kind"] == "requirement":
        checks = evidence["checks"]
        first = checks[0]
        topic = f"公开断言失败 · {first['name']}"
        condition = f"修改涉及 {first['name']} 所覆盖的行为时"
        for item in checks:
            counts = f"实际收集 {item['observed']} 项"
            if item["expected"]:
                counts += f"，登记 {item['expected']} 项"
            facts.append(f"需求 {item['id']} 的 {item['name']} 失败，{counts}")
        text = ("核对该检查的每个参数实例，逐项对照缺失或重复的情况，再复验同版本的全部公开用例。"
                if first["expected"] > 1 else "先单独复验该检查的输入边界与期望值，再确认同一版本的其余公开断言。")
        tags = ["pytest", "实例", "边界", "用例", "断言", *(item["name"] for item in checks)]
    else:
        topic = f"独立公开断言失败 · {purpose}"
        scope = "、".join(evidence["files"]) or "同仓库实现"
        condition = f"修改 {scope} 后进行 {purpose} 公开检查时"
        text = "先单独重跑失败的公开用例，核对断言的实际值与期望值，再复验同版本的完整公开测试。"
        tags = ["pytest", "断言", "用例", "回归", "公开"]
    return dict(
        topic=topic, lesson=text, condition=condition, tags=[*tags, *evidence["files"]], public_evidence=facts,
        source_run=row["run_id"], source_task=task_digest(row["request"]["task"]),
        repo_scope=row["request"]["repo_alias"],
    )


def _published(public: dict) -> FailureLesson:
    review = dict(
        cause="assertion", evidence={k: v for k, v in public.items() if k not in {"review_sha256", "updated_at"}},
        lesson=dict(id=public["id"], topic=public["topic"], tags=public["tags"], repo_scope=public["repo_scope"],
                    lesson=public["condition"] + "，" + public["lesson"], updated_at=public["updated_at"]),
    )
    try:
        return reviewed_lesson(review, public["source_task"], public["source_run"])
    except ValueError:
        raise StoreError(422, "公开经验包含不可发布的内容或来源无效") from None


def _view(record: sqlite3.Row) -> dict:
    data = json.loads(record["public_json"])
    public = dict(data, id=record["id"], status=record["status"], version=record["version"],
                  updated_at=record["updated_at"])
    public["review_sha256"] = _published(public).review_sha256
    return public


def propose(db, owner: str, run_id: str) -> dict:
    source = attempt(db, run_id, owner)
    prior = db.execute("SELECT * FROM lesson_reviews WHERE owner_id=? AND source_run=?", (owner, run_id)).fetchone()
    if prior:
        return _view(prior)
    scope = _scope(source)
    draft = _draft(db, source)
    uid = uuid4().hex
    db.execute("INSERT INTO lesson_reviews VALUES(?,?,?,?,?,?,1,'pending',?,?)",
               (uid, owner, run_id, source["root_run_id"], draft["source_task"], scope, encode(draft), now()))
    return _view(db.execute("SELECT * FROM lesson_reviews WHERE id=?", (uid,)).fetchone())


def _validate_source(db, record: sqlite3.Row) -> None:
    source = attempt(db, record["source_run"], record["owner_id"])
    if (source["root_run_id"] != record["source_root"]
            or task_digest(source["request"]["task"]) != record["source_task"]
            or _scope(source) != record["repo_digest"] or encode(_draft(db, source)) != record["public_json"]):
        raise StoreError(409, "经验与来源或公开证据不符")


def decide(db, owner: str, uid: str, body: Review) -> dict:
    key = owner, uid
    query = "SELECT * FROM lesson_reviews WHERE owner_id=? AND id=?"
    row = db.execute(query, key).fetchone()
    if not row:
        raise StoreError(404, "经验不存在")
    previous, status = {"approve": ("pending", "active"), "reject": ("pending", "rejected"),
                        "disable": ("active", "deprecated")}[body.action]
    if body.action == "approve":
        _validate_source(db, row)
    cursor = db.execute("UPDATE lesson_reviews SET status=?,version=version+1,updated_at=? "
                        "WHERE owner_id=? AND id=? AND version=? AND status=?",
                        (status, now(), *key, body.version, previous))
    if cursor.rowcount != 1:
        raise StoreError(409, "经验版本或审核状态已变化，请重新读取")
    return _view(db.execute(query, key).fetchone())


async def managed_lessons(store, row: dict, spec) -> tuple[FailureLesson, ...]:
    """首次执行冻结同仓可用经验。续跑只核验原集合，新增经验仅供新任务使用。"""
    if not spec.config.enable_memory or not spec.config.enable_lessons:
        return ()
    root = row["root_run_id"]
    scope = _scope(row)
    task = task_digest(spec.task)

    def freeze(db):
        source = attempt(db, row["run_id"], row["owner_id"])
        if (spec.source != "managed" or source["source"] != "v2" or source["root_run_id"] != root
                or _scope(source) != scope or source["request"]["repo_alias"] != spec.repo_label
                or task_digest(source["request"]["task"]) != task):
            raise StoreError(409, "任务来源已变化")
        if source["request"].get("blind"):
            return ()
        prior = db.execute("SELECT repo_digest,bindings_json FROM lesson_snapshots WHERE root_run_id=?", (root,)).fetchone()
        frozen = json.loads(prior[1]) if prior else None
        if prior and prior[0] != scope:
            raise StoreError(409, "经验适用的仓库发生变化")
        records = db.execute(
            "SELECT * FROM lesson_reviews WHERE owner_id=? AND repo_digest=? AND source_task<>? "
            "AND source_root<>? AND status='active' ORDER BY id", (row["owner_id"], scope, task, root),
        )
        lessons = []
        for record in records:
            if frozen is not None and record["id"] not in frozen:
                continue
            _validate_source(db, record)
            lessons.append(_published(_view(record)))
        binding = {item.id: item.review_sha256 for item in lessons}
        if frozen is not None and frozen != binding:
            raise StoreError(409, "已复核经验版本发生变化，不能续用旧上下文")
        if not prior:
            db.execute("INSERT INTO lesson_snapshots VALUES(?,?,?)", (root, scope, encode(binding)))
        return tuple(lessons)

    return await store.write(freeze)


def lesson_router(service) -> APIRouter:
    api = APIRouter()
    store = service.store

    @api.get("/lessons")
    async def listing(request: Request):
        owner = request.state.actor.owner_id
        return {"items": await store.read(lambda db: [_view(item) for item in db.execute(
            "SELECT * FROM lesson_reviews WHERE owner_id=? ORDER BY updated_at DESC,id", (owner,),
        )])}

    @api.post("/runs/{run_id}/lessons")
    async def create(request: Request, run_id: str, body: Proposal):
        owner = request.state.actor.owner_id
        return await store.write(lambda db: propose(db, owner, run_id))

    @api.post("/lessons/{lesson_id}/review")
    async def review(request: Request, lesson_id: str, body: Review):
        owner = request.state.actor.owner_id
        return await store.write(lambda db: decide(db, owner, lesson_id, body))

    return api

"""从私有的追加式 Trace 生成公开查询视图。回调只负责唤醒，断点和事件同事务提交。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from agent_harness.config import public_model_id as _model
from agent_harness.loop.explorer import READ_ONLY
from agent_harness.sandbox.candidate import is_test_rel_path
from agent_harness.sandbox.patch import candidate_id, manifest_digest, private_component
from agent_harness.schemas import BudgetState, LimitReason, StopReason, TokenUsage, TraceEvent
from agent_harness.server.managed_store import ManagedStoreMixin, attempt, encode, now
from agent_harness.tools.permissions import PYTEST_SCOPES


_MAX_LINE = 4 * 1024 * 1024
_BATCH = 256
_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_EVENT = re.compile(r"[a-z][a-z0-9_]{0,63}")
_EFFECTIVE = {
    "max_steps", "max_requests", "max_output_tokens", "max_cost_usd", "effective_input_bound",
    "assistant_max_output_tokens", "main_cost_reserve_usd", "approval_timeout_sec", "tool_timeout_sec",
    "use_mcp", "auto_approve_pytest", "allow_commands", "enable_plan_tool", "enable_memory",
    "enable_observation_masking", "explore", "explore_evidence", "explore_team", "review_diff",
    "requirements_count", "request_limit", "enable_lessons",
}
_DIGESTS = {
    "candidate_digest", "baseline_digest", "changes_digest", "tests_digest", "environment_digest",
    "mapping_digest", "input_digest", "pricing_digest", "arguments_digest", "digest",
}
_NUMBERS = {
    "revision", "attempt", "attempts", "passed", "public", "accepted", "net_files", "steps_used",
    "total_tokens", "total_cost_usd", "physical_requests", "reserved_cost_usd", "reserve_usd",
    "input_bound", "output_limit", "sequence", "control_seq", "tool_cursor", "operation_index",
    "duration_ms", "exit_code", "success", "is_error", "baseline_checked", "coverage_runs",
    "public_runs", "last_public_step", "last_edit", "final_public", "step", "seq", "ran", "ok",
    "trace_truncated", "original_chars", "checked", "public_denied", "coverage_denied",
}
_CODES = {
    "node", "status", "phase", "purpose", "state", "tool", "tool_name", "name", "stop_reason",
    "reason", "acceptance_reason", "final_reason", "artifact", "kind", "decision", "type", "provider",
    "error_type", "tool_call_id",
}
_REQUEST_PHASES = {"reserved": 0, "sent": 1, "unknown": 2, "released": 2, "settled": 2}
_CHILDREN = ("explorer", "explore_a", "explore_b", "review")
_NODES = {"main", "join", *_CHILDREN}
_LIFECYCLE = {"node_started", "node_finished", "node_skipped", "node_degraded", "team_joined", "review_finished"}
_STATUS = {"running", "completed", "skipped", "degraded", "cancelled", "failed", "needs_reconciliation"}
_REASONS = {
    "start", "resume", "branches_ready", "check_eligibility", "no_eligible_round",
    "step_limit", "node_step_limit", "request_limit", "unknown_price", "unknown_input_bound",
    "input_too_large", "main_reserve", "cost_limit", "no_workspace", "no_readonly_tools",
    "transient_error", "request_unknown", "cancelled", "invalid_brief", "no_valid_citation",
    "no_visible_evidence", "tool_timeout", "tool_batch_limit", "duplicate_call", "no_tool_call",
    "unexpected_tool_call", "no_edit", "no_net_changes", "no_successful_test", "missing_verifier",
    "permission_denied", "public_failed", "requirement_failed", "incomplete_diff", "no_review_material",
    "stale_evidence", "no_findings", "partial", *(reason.value for reason in StopReason),
}
_KNOWN = {
    "run_started", "run_resumed", "run_cancelled", "run_finished", "needs_reconciliation",
    "checkpoint_saved", "llm_request", "llm_response", "llm_error", "response_recovered",
    "tool_call", "tool_failure", "tool_result", "verifier_check", "public_check", "revision_changed",
    "coverage_check", "guardrail_triggered", "explorer_started", "explorer_finished", "explorer_error",
    "review_skipped", "test_observation",
    *("request_" + phase for phase in _REQUEST_PHASES),
}


def code(value: Any) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _numbers(data: dict, keys) -> dict:
    return {key: value for key, value in data.items()
            if key in keys and (isinstance(value, int) or isinstance(value, float) and isfinite(value))}


def _ids(values: Any) -> list[str]:
    return [value for value in values if code(value)] if isinstance(values, (tuple, list)) else []


def safe_budget(budget: dict) -> dict:
    result = _numbers(budget, BudgetState.model_fields)
    if "unknown_request_ids" in budget:
        result["unknown_request_ids"] = _ids(budget["unknown_request_ids"])
    return result


def safe_effective(config: dict) -> dict:
    public = _numbers(config, _EFFECTIVE)
    if "mcp_servers" in config:
        public["mcp_servers"] = [s for s in _ids(config["mcp_servers"]) if _server_id(s)]
    if "explore" in public:
        # 公告明确表达关闭状态。缺省键只为旧任务摘要兼容而保留。
        public.setdefault("explore_team", False)
        public.setdefault("review_diff", False)
    for key in ("mode", "provider", "sandbox_mode", "pricing_mode"):
        if code(config.get(key)):
            public[key] = config[key]
    if "model" in config:
        public["model"] = _model(config["model"])
    if config.get("model_source") in ("default", "profile", "environment", "env_file", "cli", "request"):
        public["model_source"] = config["model_source"]
    if config.get("price_source") in ("profile", "official_peak", "configured", "mixed", "fixed",
                                      "legacy_default", "unknown"):
        public["price_source"] = config["price_source"]
    if "pytest_scopes" in config:
        public["pytest_scopes"] = sorted(PYTEST_SCOPES.intersection(config["pytest_scopes"]))
    for key in ("pricing_digest", "requirements_digest"):
        if isinstance(config.get(key), str) and re.fullmatch("[a-f0-9]{64}", config[key]):
            public[key] = config[key]
    if isinstance(config.get("closeout"), dict):
        opts = config["closeout"]
        public["closeout"] = _numbers(opts, {"hint", "coverage", "early_coverage"})
        if opts.get("budget") in {"off", "fixed", "adaptive"}:
            public["closeout"]["budget"] = opts["budget"]
    return public


def _server_id(name: Any) -> bool:
    return bool(code(name) and re.fullmatch("[a-z][a-z0-9-]{0,23}", name)
                and not name.startswith(("sk-", "token-", "bearer-")))


def _mcp_name(server: str, name: Any) -> bool:
    if not code(name) or len(name) > 64:
        return False
    if server == "builtin":
        return name in {"read_file", "grep"}
    prefix = f"mcp__{server}__"
    return name.startswith(prefix) and bool(re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]*", name[len(prefix):]))


def _loaded(runtime: dict) -> list[dict]:
    result = []
    entries = runtime.get("mcp_loaded")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not _server_id(entry.get("id")):
            continue
        server = entry["id"]
        tools = sorted({t for t in _ids(entry.get("loaded")) if _mcp_name(server, t)})
        if tools:
            result.append(dict(id=server, builtin=server == "builtin", tools=tools, registered=True, probed=True,
                               available=True, reason="", loaded=tools))
    return result


def _record_mcp(db: sqlite3.Connection, run_id: str, event: str, data: dict) -> None:
    if event == "run_started":
        for entry in data.get("mcp_servers", []):
            db.execute("INSERT INTO run_mcp(run_id,server_id,loaded_json) VALUES(?,?,?) "
                       "ON CONFLICT(run_id,server_id) DO UPDATE SET loaded_json=excluded.loaded_json",
                       (run_id, entry["id"], encode(entry)))
    elif data.get("server") and data.get("name"):
        key = run_id, data["server"]
        existing = db.execute("SELECT called_json FROM run_mcp WHERE run_id=? AND server_id=?", key).fetchone()
        called = set(json.loads(existing[0])) if existing else set()
        called.add(data["name"])
        db.execute("INSERT INTO run_mcp(run_id,server_id,called_json) VALUES(?,?,?) "
                   "ON CONFLICT(run_id,server_id) DO UPDATE SET called_json=excluded.called_json",
                   (*key, encode(sorted(called))))


def mcp_detail(db: sqlite3.Connection, row: dict) -> list[dict]:
    """只合并本根任务到所选代次为止的调度证据。未收到装配结果时只显示选择状态。"""
    config = row["request"].get("_effective", {})
    selected = set(_ids(config.get("mcp_servers")))
    if config.get("use_mcp"):
        selected.add("builtin")
    reports = {s: dict(id=s, builtin=s == "builtin", registered=True, probed=False, available=None,
                       reason="not_loaded", tools=[], loaded=[], called=[]) for s in sorted(selected) if _server_id(s)}
    for server, loaded, called in db.execute(
        "SELECT m.server_id,m.loaded_json,m.called_json FROM run_mcp m JOIN run_control c USING(run_id) "
        "WHERE c.root_run_id=? AND c.owner_id=? AND c.generation<=? ORDER BY c.generation,m.rowid",
        (row["root_run_id"], row["owner_id"], row["generation"]),
    ):
        if loaded:
            previous = reports.get(server, {}).get("called", [])
            report = json.loads(loaded)
            report["called"] = sorted(set(report["loaded"]).intersection(previous + json.loads(called)))
            reports[server] = report
    return list(reports.values())


def _usage(data: dict) -> dict:
    usage = _numbers(data, TokenUsage.model_fields)
    if "served_model" in data:
        usage["served_model"] = _model(data["served_model"])
    return usage


def safe_fields(data: dict) -> dict:
    """先选择明确公开的字段与类型。任意文本、工具正文、参数、原始异常和提示词均不进入投影。"""
    result = _numbers(data, _NUMBERS)
    if limit := LimitReason.recorded(data.get("limit_reason")):
        result["limit_reason"] = limit.value
    for key in (_CODES | {"id", "request_id", "retry_of", "response_id"}) & data.keys():
        if code(data[key]):
            result[key] = data[key]
    for key in _DIGESTS & data.keys():
        if isinstance(data[key], str) and re.fullmatch("[0-9a-f]{64}", data[key]):
            result[key] = data[key]
    if isinstance(data.get("usage"), dict):
        result["usage"] = _usage(data["usage"])
        if requested := _model(data.get("requested_model")):
            served = result["usage"].get("served_model")
            result.update(requested_model=requested, model_mismatch=(requested != served) if served else None)
    if isinstance(data.get("budget"), dict):
        result["budget"] = safe_budget(data["budget"])
    for key in ("public", "hidden"):
        if code(data.get(key)):
            result[key] = data[key]
    if isinstance(data.get("requirements"), dict):
        result["requirements"] = {k: v for k, v in data["requirements"].items() if code(k) and code(v)}
    if isinstance(data.get("verification"), dict):
        result["verification"] = safe_fields(data["verification"])
    if "retry_request" in data:
        result["retry_request"] = _ids(data["retry_request"])
    return result


def _public_path(path: object) -> bool:
    return (isinstance(path, str) and path.isprintable() and len(path) <= 220 and ":" not in path
            and "\\" not in path and all(
                part and part not in {".", ".."} and part.rstrip(" .") == part
                and not private_component(part, root=i == 0) for i, part in enumerate(path.split("/"))
            ))


def checkpoint_changes(snapshot, revision: int) -> dict:
    """仅发布登记的净变化。文件内容只保留在私有检查点和经授权的产物中。"""
    changes = snapshot.file_hashes
    names = sorted(name for name in changes if _public_path(name))
    files = [dict(path=path, test=is_test_rel_path(path),
                  kind="added" if changes[path]["before"] is None else "modified") for path in names[:100]]
    return dict(revision=revision, count=len(changes), test_count=sum(map(is_test_rel_path, names)),
                candidate_digest=candidate_id(snapshot.baseline_digest, manifest_digest(changes)),
                files=files, truncated=len(changes) > len(files))


def _reference(item: Any, node: str, revision: int) -> dict | None:
    if not isinstance(item, dict):
        return None
    origin = item.get("node")
    if origin not in (("explore_a", "explore_b") if node == "join" else (node,)):
        return None
    path = item.get("path")
    if not _public_path(path):
        return None
    start, end = item.get("first"), item.get("last")
    uid, digest, call = item.get("id"), item.get("file_digest"), item.get("call_id")
    tools = ("diff", "public_check") if origin == "review" else ("grep", "read_file")
    if (type(start) is not int or type(end) is not int or not 1 <= start <= end <= 1_000_000
            or type(item.get("revision")) is not int or item["revision"] != revision
            or not isinstance(uid, str) or not re.fullmatch("E[1-9][0-9]?", uid)
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or item.get("tool") not in tools or not isinstance(call, str) or not call):
        return None
    return dict(node=origin, id=uid, revision=revision, path=path, first=start, last=end,
                file_digest=digest, conflict=item.get("conflict") is True, tool=item["tool"],
                call_digest=sha256(call.encode()).hexdigest())


def _node_fields(data: dict) -> dict:
    node, revision = code(data.get("node")), data.get("revision")
    if node not in _NODES or type(revision) is not int or not 0 <= revision < 2**63:
        return {}
    result = _numbers(data, {"steps", "physical_requests", "unknown_requests", "total_tokens",
                             "total_cost_usd", "accepted", "rejected", "conflicts", "summary_chars"})
    dependencies = [dep for dep in _ids(data.get("depends_on")) if dep in _NODES and dep != node]
    result.update(node=node, revision=revision, depends_on=list(dict.fromkeys(dependencies)))
    if code(data.get("status")) in _STATUS:
        result["status"] = data["status"]
    if data.get("reason"):
        result["reason"] = data["reason"] if code(data["reason"]) in _REASONS else "other"
    digest = data.get("candidate_digest")
    if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
        result["candidate_digest"] = digest
    if isinstance(data.get("evidence"), list):
        result["evidence"] = [ref for item in data["evidence"][:36] if (ref := _reference(item, node, revision))]
    return result


def _child_fields(data: dict) -> dict:
    result = _numbers(data, {"ok", "success", "duration_ms", "is_error"})
    if code(data.get("name")) in READ_ONLY:
        result["name"] = data["name"]
    identifier = data.get("tool_call_id") or data.get("id")
    if isinstance(identifier, str):
        result["call_digest"] = sha256(identifier.encode()).hexdigest()
    if isinstance(data.get("usage"), dict):
        result["usage"] = _usage(data["usage"])
    return result


def safe_requirements(evidence: dict) -> dict:
    """保留逐项判定、原始来源摘要与参数实例计数。参数值本身可能包含用户材料。"""
    result = {}
    for key, value in evidence.items():
        if not code(key) or not isinstance(value, dict):
            continue
        requirement = safe_fields(value)
        checks = []
        for item in value.get("checks") or ():
            if not isinstance(item, dict):
                continue
            check = safe_fields(item)
            expected, observed = item.get("expected"), item.get("observed")
            if isinstance(expected, (tuple, list)) and isinstance(observed, (tuple, list)):
                check.update(expected_count=len(expected), observed_count=len(observed))
            node = item.get("node")
            if (isinstance(node, str) and re.fullmatch(r"(?:[\w-]+/)*test_\w+\.py::test_\w+", node)
                    and "hidden_tests" not in node.lower().split("/")):
                check["node"] = node
            checks.append(check)
        requirement["checks"] = checks
        result[key] = requirement
    return result


def record_verification(db: sqlite3.Connection, run_id: str, data: dict) -> None:
    """快照可以重建最新验收。两次快照之间发生多次编辑，仍按每个版本保存 Trace 证据。"""
    import json

    revision = data.get("revision")
    if type(revision) is not int or not 0 <= revision < 2**63:
        return
    old = db.execute("SELECT evidence_json FROM verification_results WHERE run_id=? AND revision=?",
                     (run_id, revision)).fetchone()
    merged = json.loads(old[0]) if old else {}
    if checks := data.get("public_checks"):
        data = {**data, "public_checks": {**merged.get("public_checks", {}), **checks}}
    merged.update(data)
    db.execute("INSERT INTO verification_results VALUES(?,?,?,?) ON CONFLICT(run_id,revision) "
               "DO UPDATE SET candidate_digest=excluded.candidate_digest,evidence_json=excluded.evidence_json",
               (run_id, revision, merged.get("candidate_digest"), encode(merged)))


def record_usage(db: sqlite3.Connection, row: dict, info: dict, *, checkpoint: bool = False) -> None:
    """同一物理请求按根任务去重。Trace 可补充进度，检查点可在重启后独立重建视图。"""
    root, uid = row["root_run_id"], info.get("request_id")
    phase = info.get("phase")
    if not code(uid) or phase not in _REQUEST_PHASES or not code(info.get("node")):
        return
    prior = db.execute("SELECT * FROM run_usage WHERE root_run_id=? AND request_id=?", (root, uid)).fetchone()
    usage = (info.get("response") or {}).get("usage") if checkpoint else info.get("usage")
    usage_json = encode(_usage(usage)) if isinstance(usage, dict) else None
    sent = info.get("sent", phase not in {"reserved", "released"})
    if prior:
        if not checkpoint and _REQUEST_PHASES[phase] <= _REQUEST_PHASES[prior["phase"]]:
            return
        # 已出站但获供应方确认未计费的请求仍占一次物理尝试。
        if not checkpoint:
            sent = sent or prior["sent"]
        db.execute("UPDATE run_usage SET phase=?,sent=?,usage_json=? WHERE root_run_id=? AND request_id=?",
                   (phase, int(sent), usage_json, root, uid))
    elif checkpoint or phase == "reserved" and isinstance(info.get("attempt"), int):
        db.execute(
            "INSERT INTO run_usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (root, uid, row["run_id"], info["node"], info["step"], info["attempt"], phase, int(sent),
             info.get("reserve_usd", 0), info.get("input_digest"), info.get("pricing_digest"), usage_json,
             code(info.get("retry_of"))),
        )


@dataclass(frozen=True)
class _Line:
    offset: int
    timestamp: str
    event_type: str
    step: int
    payload: dict


def _read(path: Path, identity: str, run_id: str, offset: int, limit: int, source: str) -> tuple[list[_Line], int, bool]:
    lines = []
    with path.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        if identity != _identity(stat) or stat.st_size < offset:
            raise ValueError("Trace 被替换或截断，无法从已确认的位置继续")
        stream.seek(offset)
        for _ in range(limit):
            raw = stream.readline(_MAX_LINE)
            if not raw:
                break
            oversized = False
            while not raw.endswith(b"\n"):
                if len(raw) < _MAX_LINE:
                    return lines, offset, True
                oversized = True
                raw = stream.readline(_MAX_LINE)
            try:
                if oversized:
                    raise ValueError
                event = TraceEvent.model_validate_json(raw)
                if event.run_id != run_id or event.step >= 2**63:
                    raise ValueError
                name = event.event_type if _EVENT.fullmatch(event.event_type) else "trace_event"
                if name == "mcp_called":
                    server, tool = event.payload.get("server"), event.payload.get("name")
                    data = dict(server=server, name=tool) if _server_id(server) and _mcp_name(server, tool) else {}
                elif source == "main" and name == "memory_loaded":
                    info = event.payload
                    groups = info.get("conflict_groups")
                    data = dict(
                        rules_loaded=bool(info.get("rules_chars")),
                        scanned=info.get("lessons_scanned") if type(info.get("lessons_scanned")) is int else 0,
                        selected=[uid for uid in _ids(info.get("lesson_ids")) if re.fullmatch("[0-9a-f]{32}", uid)],
                        conflicts=len(groups) if isinstance(groups, list) else 0,
                    )
                elif source == "main" and name in _LIFECYCLE:
                    data = _node_fields(event.payload)
                elif name == "explorer_finished":
                    data = _numbers(event.payload, {"steps", "total_tokens", "summary_chars"})
                    evidence = event.payload.get("evidence")
                    if isinstance(evidence, dict):
                        data.update(_numbers(evidence, {"verified_count", "observed", "rejected"}))
                elif source in {"explore_a", "explore_b", "review"}:
                    if name == "evidence_observed" and event.payload.get("node") == source:
                        data = _node_fields(event.payload)
                    else:
                        data = _child_fields(event.payload) if name in _KNOWN else {}
                else:
                    data = safe_fields(event.payload) if name in _KNOWN else {}
                if source == "main" and name == "run_started" and isinstance(event.payload.get("runtime"), dict):
                    runtime = event.payload["runtime"]
                    if reports := _loaded(runtime):
                        data["mcp_servers"] = reports
                if source == "main" and name == "coverage_check" and isinstance(event.payload.get("evidence"), dict):
                    data["requirements"] = safe_requirements(event.payload["evidence"])
                lines.append(_Line(offset, event.timestamp.isoformat(), name, event.step, data))
            except (ValueError, RecursionError):
                lines.append(_Line(offset, now(), "trace_invalid", 0, {}))
            offset = stream.tell()
    return lines, offset, False


def _identity(stat: os.stat_result) -> str:
    return f"{stat.st_dev:x}-{stat.st_ino:x}"


def _position(db, key: tuple) -> tuple[int, bool]:
    position = db.execute("SELECT offset,incomplete FROM projection_offsets WHERE run_id=? AND source=? AND file_id=?",
                          key).fetchone()
    return (position[0], bool(position[1])) if position else (0, False)


class TraceProjector:
    def __init__(self, store: ManagedStoreMixin, run_id: str, generation: int, trace_dir: Path,
                 *, batch_size: int = _BATCH):
        if not 1 <= batch_size <= _BATCH:
            raise ValueError("每批完整事件数必须在 1 到 256 之间")
        self.batch_size = batch_size
        self.store, self.run_id, self.generation = store, run_id, generation
        self.trace_dir = Path(trace_dir).absolute()
        self._lock, self._wake = asyncio.Lock(), asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stopping = False

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._work(), name=f"trace-{self.run_id}")

    def notify(self, event: TraceEvent) -> None:
        self._wake.set()

    async def _work(self) -> None:
        while not self._stopping:
            self._wake.clear()
            await self.flush()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=0.25)
            except TimeoutError:
                pass

    async def close(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._task:
            await self._task
        await self.flush(final=True)

    async def flush(self, *, final: bool = False) -> None:
        async with self._lock:
            for source, folder, uid in (
                ("main", self.trace_dir, self.run_id),
                *((node, self.trace_dir / "exploration", f"{self.run_id}-{node}") for node in _CHILDREN),
            ):
                path = folder / f"{uid}.jsonl"
                if path.is_file():
                    if path.resolve() != path or not path.is_relative_to(self.trace_dir):
                        raise ValueError("Trace 不在任务目录内")
                    await self._project(path, source, uid, final)

    async def _project(self, path: Path, source: str, uid: str, final: bool) -> None:
        identity = _identity(path.stat())
        key = self.run_id, source, identity
        while True:
            position = await self.store.read(lambda db: _position(db, key))
            offset, incomplete = position
            lines, end, partial = await asyncio.to_thread(_read, path, identity, uid, offset, self.batch_size, source)
            marker = partial and final and not incomplete
            if not lines and not marker:
                return

            def commit(db):
                row = attempt(db, self.run_id, generation=self.generation)
                if _position(db, key) != position:
                    return False
                seq = row["last_seq"]
                entries = []
                for item in lines:
                    seq += 1
                    entries.append((self.run_id, seq, item.timestamp, item.event_type, item.step,
                                    encode(item.payload), source, identity, item.offset))
                    if item.event_type in {"mcp_called", "run_started"}:
                        _record_mcp(db, self.run_id, item.event_type, item.payload)
                    if source != "main":
                        continue
                    if item.event_type == "memory_loaded":
                        effective = row["request"].get("_effective", {})
                        state = dict(item.payload, lessons_enabled=bool(
                            effective.get("enable_memory") and effective.get("enable_lessons", True)
                        ))
                        db.execute("INSERT INTO run_memory VALUES(?,?) ON CONFLICT(run_id) DO UPDATE "
                                   "SET detail_json=excluded.detail_json", (self.run_id, encode(state)))
                    if item.event_type == "explorer_finished" or (
                        item.event_type in _LIFECYCLE and "status" in item.payload
                    ):
                        # 主轨迹里的显式状态优先于子轨迹的最后一个工具事件，跨批、重读仍保持一致。
                        data = dict(item.payload)
                        if item.event_type == "explorer_finished":
                            node, status = "explorer", item.event_type
                            data.update(depends_on=[], revision=0)
                        else:
                            node, status = data.pop("node"), data.pop("status")
                        db.execute("INSERT INTO run_nodes VALUES(?,?,?,?,?) ON CONFLICT(run_id,node_id) DO UPDATE "
                                   "SET status=excluded.status,step=MAX(step,excluded.step),detail_json=excluded.detail_json",
                                   (self.run_id, node, status, item.step, encode(data)))
                    elif item.event_type.startswith("request_"):
                        record_usage(db, row, {**item.payload, "step": item.step, "phase": item.event_type[8:]})
                    elif item.event_type in {"revision_changed", "coverage_check", "public_check"}:
                        report = item.payload
                        if item.event_type == "public_check":
                            report = {k: v for k, v in item.payload.items() if k in _DIGESTS or k == "revision"}
                            report["public_checks"] = {item.payload.get("purpose", "public"): item.payload}
                        record_verification(db, self.run_id, report)
                if lines:
                    db.executemany("INSERT INTO run_events(run_id,seq,timestamp,event_type,step,payload_json,"
                                   "source,file_id,line_offset) VALUES(?,?,?,?,?,?,?,?,?)", entries)
                    db.execute("INSERT INTO run_nodes(run_id,node_id,status,step) VALUES(?,?,?,?) "
                               "ON CONFLICT(run_id,node_id) DO UPDATE SET status=excluded.status,step=MAX(step,excluded.step) "
                               "WHERE run_nodes.detail_json IS NULL",
                               (self.run_id, source, lines[-1].event_type, max(item.step for item in lines)))
                if marker:
                    seq += 1
                    db.execute("INSERT INTO run_events(run_id,seq,timestamp,event_type,step,payload_json,source) "
                               "VALUES(?,?,?,'trace_incomplete',0,'{}',?)", (self.run_id, seq, now(), source))
                db.execute("UPDATE run_control SET last_seq=? WHERE run_id=?", (seq, self.run_id))
                db.execute("INSERT INTO projection_offsets VALUES(?,?,?,?,?) ON CONFLICT(run_id,source,file_id) "
                           "DO UPDATE SET offset=excluded.offset,incomplete=excluded.incomplete",
                           (*key, end, int(partial and final)))
                return True

            if await self.store.write(commit) and len(lines) < self.batch_size:
                return

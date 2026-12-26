"""中断的同题实验按完整配对分析。原始记录和严格全量报告保持不变。"""
import argparse
from collections import Counter
import hashlib
from itertools import combinations
import json
from pathlib import Path
import re
import tempfile

from agent_harness.evals.runner import TrialResult
from agent_harness.loop.checkpoint import SnapshotV2, load_snapshot
from agent_harness.sandbox.patch import private_component
from scripts.study_report import detail, paired, request_metrics, require, summarize, trace_events, write_json


_BRANCHES = ("explore_a", "explore_b")
_FLAGS = ("explore", "explore_evidence", "explore_team", "review_diff")


def _attempts(directory, run_id):
    attempts, seen = [], set()
    while run_id:
        require(run_id not in seen, "续跑链存在环")
        seen.add(run_id)
        events = trace_events(directory, run_id)
        start = [e.payload for e in events if e.event_type == "run_started"]
        resumes = [e.payload for e in events if e.event_type == "run_resumed"]
        require(len(start) == 1 and len(resumes) <= 1, "尝试缺少唯一的开始或恢复记录")
        attempts.append((run_id, start[0], events))
        run_id = resumes[0]["parent_run_id"] if resumes else None
    attempts.reverse()
    first, config, _ = attempts[0]
    for _, start, events in attempts:
        require(all(start.get(flag, False) == config.get(flag, False) for flag in _FLAGS), "续跑协作配置漂移")
        require(start.get("runtime", {}).get("binding_digest") == config.get("runtime", {}).get("binding_digest"),
                "续跑绑定不一致")
        require(all(e.payload.get("root_run_id", first) == first for e in events
                    if e.event_type in {"run_resumed", "checkpoint_saved"}), "混入其他根任务")
    return attempts


def _reference(ref):
    """只比较实际提交给节点的结构化定位。合并后可以增加分歧标记，不能改动来源。"""
    node, uid, revision = ref["node"], ref["id"], ref["revision"]
    require(node in (*_BRANCHES, "review") and re.fullmatch("E[1-9][0-9]?", uid)
            and type(revision) is int and revision >= 0, "引用缺少节点、编号或版本")
    path, first, last = ref["path"], ref["first"], ref["last"]
    require(path.isprintable() and len(path) <= 220 and ":" not in path and "\\" not in path
            and all(s and s not in {".", ".."} and s.rstrip(" .") == s and not private_component(s, root=i == 0)
                    for i, s in enumerate(path.split("/")))
            and type(first) is type(last) is int and 1 <= first <= last
            and re.fullmatch("[a-f0-9]{64}", ref["file_digest"]), "引用位置不合法")
    return (node, uid, revision), (path, first, last, ref["file_digest"], ref["tool"], ref["call_id"])


def _sources(directory, attempts):
    observed = {}
    for run_id, _, _ in attempts:
        for node in (*_BRANCHES, "review"):
            successful = set()
            for event in trace_events(directory, run_id, child=node):
                p = event.payload
                if event.event_type == "tool_result" and p["ok"]:
                    successful.add((node, p["tool_call_id"], p["name"]))
                if event.event_type != "evidence_observed":
                    continue
                for ref in p["evidence"]:
                    key, position = _reference(ref)
                    require(node == p["node"] == ref["node"] and p["revision"] == ref["revision"],
                            "来源节点或版本不一致")
                    cid, tool = ref["call_id"], ref["tool"]
                    if node == "review":
                        prefix = {"diff": "diff", "public_check": "check"}.get(tool)
                        require(prefix and re.fullmatch(prefix + "-[a-f0-9]{24}", cid), "复核材料类型不明")
                    else:
                        require(tool in {"read_file", "grep"} and (node, cid, tool) in successful,
                                "调查未对应成功的只读调用")
                    require(observed.setdefault(key, position) == position, "同节点同版本的引用位置漂移")
    return observed


def _single_handoff(directory, run_ids, payload, gold):
    """旧单助手记录的是调用编号与展示位置，不能把缺失的文件摘要补成已核验。"""
    children = [run_id + "-explorer" for run_id in run_ids]
    require(payload["child_run_id"] in children, "子任务身份不一致")
    info = payload["evidence"]
    observed, positions = {}, set()
    # 续跑时，读取可能早于交接。成功调用与位置必须来自同代，不能向下一代借编号。
    for run_id in run_ids[:children.index(payload["child_run_id"]) + 1]:
        successful = {}
        for event in trace_events(directory, run_id, child="explorer"):
            p = event.payload
            if event.event_type == "tool_result" and p["ok"]:
                successful[p["tool_call_id"]] = p["name"]
            if event.event_type == "explorer_sources":
                cid = p["call_id"]
                require(successful.get(cid) in {"read_file", "grep"}, "来源没有对应的成功调用")
                for key, location in p["locations"].items():
                    require(observed.setdefault(key, location) == location, "单助手编号对应多个位置")
                    positions.add((cid, key, location, successful[cid]))
    require(len(observed) == info["observed"], "单助手来源数与交接不一致")
    cites = info["cited"]
    for key, anchor in cites.items():
        cid = anchor["call_id"]
        first, last = anchor["first"], anchor["last"]
        loc = f"{anchor['path']}:{first}" + (f"-{last}" if first != last else "")
        require(1 <= first <= last and (cid, key, loc, anchor["tool"]) in positions, "引用未对应到成功读取")
    require(payload["summary_chars"] <= 1200 and len(cites) <= 3, "交接摘要超限")
    require(info["verified_count"] == (0 if info["fallback"] else len(cites)), "引用数量不符")
    return dict(count=info["verified_count"], fallback=info["fallback"], rejected=info["rejected"],
                locations=len(cites), reference_hit=any(s["path"] in gold for s in cites.values()))


def audit_trace(path: Path, *, gold=None, checkpoint: Path | None = None):
    """从最后一代的轨迹逆查根任务。仅汇报计数，不导出位置、源码、提示词或模型回答。"""
    require(path.suffix == ".jsonl", "应指定主轨迹 JSONL 文件")
    attempts = _attempts(path.parent, path.stem)
    settings = {key: attempts[0][1].get(key, False) for key in _FLAGS}
    events = [event for _, _, part in attempts for event in part]
    final = next((event.payload for event in reversed(events) if event.event_type == "run_finished"), None)
    ledger = None
    if checkpoint is not None:
        snapshot = load_snapshot(checkpoint)
        require(isinstance(snapshot, SnapshotV2) and snapshot.root_run_id == attempts[0][0]
                and snapshot.run_id == path.stem and snapshot.task == attempts[0][1]["task"]
                and all(snapshot.sequence >= e.payload["sequence"] for e in events
                        if e.event_type == "checkpoint_saved"), "快照与根任务、代次或进度不一致")
        ledger = snapshot.ledger
    metrics = request_metrics(events, final["budget"] if final else None, ledger=ledger)
    sources = _sources(path.parent, attempts)
    accepted, branches, latest = {}, set(), {}
    joined = reviews = conflicts = rejected = revision = 0
    legacy, legacy_observed = None, 0
    skipped = Counter()
    for event in events:
        p = event.payload
        if event.event_type == "revision_changed":
            revision = max(revision, p["revision"])
        if event.event_type == "explorer_finished" and p.get("evidence") is not None:
            require(legacy is None and settings["explore_evidence"], "单助手证据重复或未启用")
            run_ids = [run_id for run_id, _, _ in attempts]
            legacy = _single_handoff(path.parent, run_ids[:run_ids.index(event.run_id) + 1], p, gold or ())
            legacy_observed = p["evidence"]["observed"]
            rejected += legacy["rejected"]
            if legacy["count"]:
                for key, anchor in p["evidence"]["cited"].items():
                    accepted["explorer", key, 0] = (anchor["path"],)
        if event.event_type not in {"node_finished", "node_degraded", "node_skipped", "team_joined", "review_finished"}:
            continue
        node = p["node"]
        latest[node] = p
        if node not in _BRANCHES and event.event_type not in {"team_joined", "review_finished"}:
            continue
        require(settings["review_diff" if node == "review" else "explore_team"], "未开启的节点产生了结果")
        refs = p.get("evidence", [])
        keys = set()
        for ref in refs:
            key, position = _reference(ref)
            require(key not in keys and ref["revision"] == p["revision"] and sources.get(key) == position,
                    "引用重复、版本漂移或无真实来源")
            keys.add(key)
            if node in _BRANCHES:
                require(ref["node"] == node, "跨节点冒用编号")
                branches.add(key)
            else:
                require((node == "join" and key in branches) or node == ref["node"] == "review", "交接冒用来源")
                accepted[key] = position
        require(len(keys) == p.get("accepted", 0) and len(keys) <= (6 if node == "join" else 3)
                and p.get("summary_chars", 0) <= 1200, "节点引用或摘要超限")
        if node in _BRANCHES:
            continue
        joined += node == "join"
        reviews += node == "review"
        rejected += p.get("rejected", 0)
        conflicts += p.get("conflicts", 0)
        if p["status"] == "skipped":
            skipped[node] += 1
    if final:
        require(joined == int(settings["explore_team"]), "双路探索缺少唯一合并记录")
        require(bool(reviews) == settings["review_diff"], "复核缺少判定记录")
    if metrics:
        for node, p in latest.items():
            by_node = metrics["by_node"].get(node, {})
            for key in ("steps", "physical_requests", "unknown_requests", "total_tokens", "total_cost_usd"):
                require(p[key] == by_node.get(key, 0), f"节点与物理账本不符 {key}")
    result = dict(attempts=len(attempts), configured=settings, requests=metrics,
                  team_joins=joined, review_checks=reviews, skipped=dict(skipped),
                  legacy_observed=legacy_observed, legacy_verified=legacy["count"] if legacy else 0,
                  file_digest_references=sum(node != "explorer" for node, _, _ in accepted),
                  observed=len(sources) + legacy_observed, accepted=len(accepted), rejected=rejected, conflicts=conflicts,
                  accepted_by_node=dict(Counter(node for node, _, _ in accepted)),
                  current_references=sum(version == revision for _, _, version in accepted),
                  final_revision=revision)
    if gold is not None:
        result["reference_hit"] = any(value[0] in gold for value in accepted.values())
    return result


def bindings(run, trial, meta, gold):
    events = trace_events(run / "traces", trial.run_id)
    start = next(e.payload for e in events if e.event_type == "run_started")
    settings = {**meta["config"], **meta["arms"][trial.variant]}
    for flag in ("explore_team", "review_diff"):
        require(settings.get(flag, False) == start.get(flag, False), f"协作开关不一致 {flag}")
    for key in ("retrieval", "retrieval_packages_only", "explore", "explore_evidence",
                "max_memory_lessons", "memory_tag_pairs", "enable_observation_masking",
                "retain_observation_chars", "skills", "match_skills", "max_steps", "max_cost_usd"):
        if key in settings and key in start:
            require(settings[key] == start[key], f"配置不一致 {trial.run_id} {key}")
    result = {}
    for event in events:
        p = event.payload
        if event.event_type == "memory_loaded":
            require(all(item["source_task"] != trial.task_id for item in p["lesson_matches"]), "来源题泄漏")
            require(not set(p["lesson_ids"]).intersection(p["inactive_ids"]), "已停用经验仍被注入")
            if meta["study"] == "memory_lifecycle":
                removed = meta["retired_lesson"]
                require((removed in p["inactive_ids"]) == (trial.variant == "retired"), "经验状态不符")
                require(trial.variant != "none" or not p["lesson_ids"], "空白对照发生了经验注入")
            result["lessons"] = p["lesson_ids"]
        if event.event_type == "explorer_finished" and p.get("evidence") is not None:
            require("handoff" not in result, "单助手重复交接")
            result["handoff"] = _single_handoff(run / "traces", [trial.run_id], p, gold[trial.task_id])
    if settings.get("explore_evidence"):
        require("handoff" in result, "缺少探索交接记录")
    if settings.get("explore_team") or settings.get("review_diff"):
        audit = audit_trace(run / "traces" / (trial.run_id + ".jsonl"), gold=gold[trial.task_id])
        result["coordination"] = {key: value for key, value in audit.items() if key != "requests"}
    if meta["study"] == "memory_lifecycle":
        require("lessons" in result, "缺少经验记录")
    return result


def analyze(run: Path):
    meta = json.loads((run / "study.json").read_text(encoding="utf8"))
    truth = Path(meta["suite"]).parent / "verification.jsonl"
    require(hashlib.sha256(truth.read_bytes()).hexdigest() == meta["verification_sha256"], "题库版本不符")
    gold = {x["id"]: set(x["changed"]) for x in map(json.loads, truth.read_text(encoding="utf8").splitlines())}
    trials = [TrialResult.model_validate_json(line)
              for line in (run / "trials.jsonl").read_text(encoding="utf8").splitlines()]
    arms = list(meta["arms"])
    planned = {tuple(job) for job in meta["jobs"]}
    require(len(planned) == len(meta["jobs"]), "计划内有重复任务")
    rows = {(t.task_id, t.variant, t.trial_index): t for t in trials}
    require(len(trials) == len(rows) == len({t.run_id for t in trials}) and rows.keys() <= planned,
            "重复或混入其他批次")
    patches = {t.run_id: t for t in trials if t.patch_path}
    require(not any(t.patch_error or (t.passed and not t.patch_path) for t in trials), "补丁缺失或导出错误")
    checked, drift = set(), []
    for path in sorted(run.glob("replay-*.json")):
        for replay in json.loads(path.read_text(encoding="utf8")):
            source = patches[replay["run_id"]]
            require((source.public_passed, source.hidden_passed) == (replay["public"], replay["hidden"]),
                    "补丁回放的公开或隐藏测试结果不同，停止统计")
            checked.add(source.run_id)
            exact = source.verifier_reason == replay["reason"]
            require(exact == replay["same"], "复验标志不符")
            if not exact:
                drift.append(dict(task=source.task_id, variant=source.variant, repeat=source.trial_index,
                                  initial=source.verifier_reason, replayed=replay["reason"]))
    require(checked == patches.keys(), "存在未复验的补丁")
    valid = {}
    interrupted = []
    for key, trial in rows.items():
        if trial.error:
            interrupted.append(dict(task=trial.task_id, variant=trial.variant, repeat=trial.trial_index,
                                    reason="balance" if "insufficient_balance" in trial.error else "runtime"))
            continue
        valid[key] = {**detail(run, trial, meta), **bindings(run, trial, meta, gold)}
    matrix = sorted({(t, i) for t, _, i in planned})
    require(all((t, arm, i) in planned for t, i in matrix for arm in arms), "试验设计没有配对")
    remaining = [(t, i) for t, i in matrix if any((t, arm, i) not in valid for arm in arms)]
    complete = [valid[t, arm, i] for t, i in matrix if (t, i) not in remaining for arm in arms]
    require(complete, "没有完整的同题对照")
    exclusions = {(row["task"], row["repeat"]) for row in drift}
    exact = [row for row in complete if (row["task"], row["repeat"]) not in exclusions]
    scores = {arm: summarize([row for row in complete if row["variant"] == arm]) for arm in arms}
    contrasts = {f"{a}/{b}": paired(complete, [a, b])[b] for a, b in combinations(arms, 2)}
    return dict(study=meta["study"], planned=len(planned), attempted=len(rows), valid=len(valid),
                complete=len(complete), interrupted=interrupted, remaining_groups=remaining,
                unpaired=len(valid)-len(complete), rechecked=len(checked), drift=drift,
                observed_tokens=sum(t.total_tokens for t in trials),
                estimated_usd=round(sum(t.cost_usd for t in trials), 6),
                by_arm=scores, pairs=contrasts, trials=complete,
                strict_pairs={arm: dict(Counter("passed" if r["passed"] else "failed"
                                                 for r in exact if r["variant"] == arm)) for arm in arms})


def main():
    p = argparse.ArgumentParser(description="只使用完成配对的试次，逐一核查真实轨迹、交接证据和回放")
    p.add_argument("runs", type=Path, nargs="*")
    p.add_argument("--audit-trace", type=Path, help="从最后一代主轨迹离线核对协作证据和逐笔用量")
    p.add_argument("--checkpoint", type=Path, help="与 --audit-trace 同用，核对 V2 物理账本")
    args = p.parse_args()
    if bool(args.runs) == bool(args.audit_trace) or args.checkpoint and not args.audit_trace:
        p.error("指定实验目录或单独使用 --audit-trace")
    if args.audit_trace:
        print(json.dumps(audit_trace(args.audit_trace, checkpoint=args.checkpoint), ensure_ascii=False, indent=2))
        return
    data = {}
    for run in args.runs:
        report = analyze(run)
        label = report["study"]
        require(label not in data, "一次只对比每种实验的一批")
        data[label] = report
        print(label, report["complete"], "/", report["planned"], "实际派发", report["attempted"])
        print("配对双测 / 正常交付", {a: (d["passed"], d["completed"]) for a, d in report["by_arm"].items()})
        print("复验", report["rechecked"], "原因变化", report["drift"])
    out = Path(tempfile.mkdtemp(dir="runs", prefix="effects-")) / "paired.json"
    write_json(out, data)
    print(out)


if __name__ == "__main__":
    main()

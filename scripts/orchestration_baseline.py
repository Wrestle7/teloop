"""离线核对开发集单次 Flash 记录。只复核已存终审判定，不加载终审题或发起请求。"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))

from agent_harness.evals.runner import TrialResult, summarize_variant
from agent_harness.sandbox.candidate import tree_hashes
from agent_harness.sandbox.patch import (
    _preview, candidate_id, change_hashes, checked_path, manifest_digest, read_patch,
)


SCRATCH = ROOT / ".tmp_sandbox/orchestration/evidence"
TASKS = {f"task_{prefix}{i:02d}": group for prefix, group, count in (
    ("g", "general", 24), ("c", "coding", 6),
) for i in range(1, count + 1)}
RATES = {"uncached": 0.30, "cached": 0.006, "output": 1.20}
PRICING = "67c3192328d85cd4db24fd56d36caf0503015ded72e4d22072fd2096e9d88131"
TOKENS = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_prompt_tokens")
TOOLS = ["edit_file", "grep", "list_files", "read_file", "run_pytest", "update_plan"]


class BaselineError(ValueError):
    """只含已验证的题号、序号和固定诊断，避免底层异常泄漏原文。"""


def require(ok: object, reason: str) -> None:
    if not ok:
        raise BaselineError(reason)


def unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), "JSON 字段重复")
    return result


def load(path: Path, *, lines: bool = False):
    require(path.resolve() == path and path.is_file(), "记录缺失或含重定向")
    data = path.read_bytes()
    if lines:
        return [json.loads(line, object_pairs_hook=unique) for line in data.splitlines()]
    return json.loads(data, object_pairs_hook=unique)


def index(rows: list[dict], key: str, label: str) -> dict[str, dict]:
    result = {row[key]: row for row in rows}
    require(len(rows) == len(result), f"{label} 编号重复")
    return result


def fingerprint(data: bytes) -> str:
    return sha256(data).hexdigest()


def valid_digest(value: str) -> bool:
    return bool(re.fullmatch("[a-f0-9]{64}", value))


def validate_config(start: dict, task: dict) -> dict:
    runtime = start["runtime"].copy()
    checks = task["requirements"]
    digest = fingerprint(json.dumps(checks, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    require(start["task"] == task["prompt"] and start["closeout"]["requirements"] == checks
            and runtime.pop("requirements_count") == len(checks)
            and runtime.pop("requirements_digest") == digest, "公开题面或需求不符")
    require(valid_digest(runtime.pop("binding_digest")), "运行绑定摘要缺失")
    expected = {
        "provider": "deepseek", "model": "deepseek-flash", "temperature": 0.0, "max_steps": 20,
        "max_requests": 10, "request_limit": 10, "max_cost_usd": 0.05, "max_output_tokens": 1536,
        "input_token_upper_bound": 65536, "effective_input_bound": 65536, "enable_observation_masking": True,
        "use_mcp": False, "sandbox_mode": "docker", "enable_memory": False, "enable_lessons": False,
        "pricing_digest": PRICING, "pricing_mode": "priced", "price_source": "official_peak",
        "enable_plan_tool": True, "explore": False, "explore_evidence": False, "retrieval": "off",
        "skills": False, "allow_commands": False, "tools": TOOLS,
        "closeout": {"hint": False, "coverage": True, "early_coverage": False, "budget": "off"},
    }
    require(all(runtime[key] == value for key, value in expected.items())
            and all(start[key] == runtime[key] for key in start.keys() & runtime.keys() - {"closeout"})
            and sorted(start["selected_tools"]) == TOOLS and start["explore_team"] is False
            and start["review_diff"] is False, "运行配置与开发基线不符")
    return {**expected, "explore_team": False, "review_diff": False, "runtime_digest": manifest_digest(runtime)}


def check_candidate(traces: Path, source: Path, trial: dict, public: dict) -> dict:
    files = tree_hashes(source, source=True)
    baseline = manifest_digest(files)
    patch = traces / "patches" / (trial["run_id"] + ".patch")
    changes = {}
    patch_sha = None
    if trial["patch_path"] is not None:
        require(Path(trial["patch_path"]).name == patch.name and patch.resolve() == patch, "补丁路径不符")
        data, meta = read_patch(patch)
        require(all(files.get(name) == item["before"] for name, item in meta["files"].items()),
                "补丁写前摘要与公开基线不符")
        before = {name: checked_path(source, name).read_bytes() if name in files else None for name in meta["files"]}
        SCRATCH.mkdir(parents=True, exist_ok=True)
        require(SCRATCH.resolve() == SCRATCH, "预演目录含重定向")
        changes = _preview(data, meta["files"], before, directory=SCRATCH)
        patch_sha = fingerprint(data)
    else:
        require(not patch.exists() and not patch.with_suffix(".patch.json").exists(), "未登记的补丁")
    net = manifest_digest(change_hashes(changes))
    candidate = candidate_id(baseline, net)
    hashes = {"baseline_digest": baseline, "changes_digest": net, "candidate_digest": candidate}
    for row in [trial, public] + ([meta] if changes else []):
        require(all(row[key] == value for key, value in hashes.items()), "候选摘要与实际变更不符")
    closeout = trial["closeout"]
    require(closeout["candidate_digest"] == candidate and (closeout["net_files"] or 0) == len(changes)
            and closeout["revision"] == public["revision"], "验收版本与交付不符")
    return {**hashes, "changed_files": len(changes), "patch_sha256": patch_sha}


def usage_from_receipt(receipt: dict) -> dict:
    usage = receipt["usage"]
    prompt, output, total = (usage[k] for k in TOKENS[:3])
    hit, miss = usage["prompt_cache_hit_tokens"], usage["prompt_cache_miss_tokens"]
    require(all(type(n) is int and n >= 0 for n in (prompt, output, total, hit, miss))
            and prompt == hit + miss and total == prompt + output
            and 0 < prompt <= 65536 and output <= 1536, "回执用量不符")
    cost = (miss * RATES["uncached"] + hit * RATES["cached"]) / 1_000_000
    cost = round(cost + output / 1_000_000 * RATES["output"], 8)
    return dict(prompt_tokens=prompt, completion_tokens=output, total_tokens=total,
                cached_prompt_tokens=hit, cost_usd=cost)


def reconcile_requests(events: list[dict], trial: dict, outbound: dict, receipts: dict, ids: set[str]) -> dict:
    """物理请求一笔一核。出站与回执按题号和物理序号关联，不依赖并发写盘顺序。"""
    budget = trial["budget"]
    count = budget["physical_requests"]
    require(type(count) is int and 0 < count <= 10, "物理请求数无效")
    order = ["llm_request", "request_reserved", "request_sent", "request_settled", "llm_response"]
    requests = [e for e in events if e["event_type"].startswith(("llm_", "request_"))]
    blocked = int(trial.get("limit_reason") == "request_limit")
    require([e["event_type"] for e in requests] == order * count + ["llm_request"] * blocked,
            "预占、发送、结算和响应顺序不符")
    totals = dict.fromkeys(TOKENS, 0)
    cost = 0.0
    plan_only = plan_tokens = 0
    for i in range(count):
        number = i + 1
        item = f"{trial['task_id']}-{number}"
        batch = requests[5 * i:5 * i + 5]
        llm, reserve, sent, settled, response = (e["payload"] for e in batch)
        request_id = reserve["request_id"]
        require(all(e["step"] == number for e in batch) and llm["main_turn"] == number
                and all(e["node"] == "main" for e in (llm, reserve, sent, settled))
                and request_id == sent["request_id"] == settled["request_id"] and request_id not in ids
                and re.fullmatch("[a-f0-9]{32}", request_id) and sent["physical_requests"] == number,
                f"第 {number} 笔请求 ID 重复或序号不符")
        ids.add(request_id)
        require(reserve["attempt"] == 1 and reserve["pricing_digest"] == PRICING
                and reserve["input_bound"] == 65536 and reserve["output_limit"] == 1536
                and valid_digest(reserve["input_digest"]) and reserve["reserve_usd"] == 0.021504
                and settled["reserved_cost_usd"] == 0, f"第 {number} 笔预占不符")
        require(item in outbound and item in receipts, f"第 {number} 笔出站或回执缺失")
        wire, receipt = outbound.pop(item), receipts.pop(item)
        times = [e["timestamp"] for e in batch]
        times[3:3] = [wire["utc"], receipt["utc"]]
        times = [datetime.fromisoformat(t) for t in times]
        require(wire["item"] == receipt["item"] == item and times == sorted(times) and times[0].tzinfo
                and valid_digest(wire["sha256"]) and wire["bytes"] > 0
                and receipt["http"] == 200 and receipt["finish"] == response["finish_reason"]
                and settled["model_mismatch"] is False and receipt["model"] == settled["requested_model"]
                == settled["usage"]["served_model"] == "deepseek-flash", f"第 {number} 笔出站与回执不符")
        usage = usage_from_receipt(receipt)
        for key in TOKENS:
            totals[key] += usage[key]
        cost = round(cost + usage["cost_usd"], 8)
        require(all(settled["usage"][k] == v for k, v in usage.items()) and response["usage"] == settled["usage"]
                and settled["total_tokens"] == totals["total_tokens"]
                and response["total_cost_usd"] == settled["total_cost_usd"] == cost,
                f"第 {number} 笔用量或估算费用不符")
        if response["tool_names"] == ["update_plan"]:
            plan_only += 1
            plan_tokens += usage["total_tokens"]
    require(budget["physical_requests_complete"] is True and not budget["unknown_request_ids"]
            and all(budget[k] == 0 for k in ("reserved_cost_usd", "unknown_requests",
                                             "missing_usage_requests", "unpriced_requests"))
            and budget["delta_requests"] == budget["steps_used"] == trial["steps_used"] == count
            and budget["delta_tokens"] == totals["total_tokens"]
            and budget["delta_cost_usd"] == budget["total_cost_usd"] == trial["cost_usd"] == cost
            and all(budget[k] == totals[k] for k in TOKENS) and all(trial[k] == totals[k] for k in TOKENS[:3]),
            "终态账本与逐笔核算不符")
    return {**totals, "cost_usd": cost, "physical_requests": count, "blocked_requests": blocked,
            "plan_only_requests": plan_only, "plan_only_tokens": plan_tokens}


def check_outcome(events: list[dict], trial: dict) -> dict:
    finished = events[-1]["payload"]
    stop, limit = trial["stop_reason"], trial.get("limit_reason")
    guards = [e["payload"] for e in events if e["event_type"] == "guardrail_triggered"]
    require(stop in {"completed", "max_cost", "loop_detected"} and finished["stop_reason"] == stop
            and finished.get("limit_reason") == limit == ("request_limit" if stop == "max_cost" else None)
            and [g["reason"] for g in guards] == ([] if stop == "completed" else [limit or stop])
            and finished["budget"] == trial["budget"] and finished["closeout"] == trial["closeout"],
            "停止原因、拦截或终态与试次不符")
    if limit:
        require(guards[0]["limit_reason"] == limit and guards[0]["budget"] == trial["budget"]
                and trial["budget"]["physical_requests"] == 10, "请求上限缺少账本证据")
    public, hidden = trial["public_passed"], trial["hidden_passed"]
    checks = [e["payload"] for e in events if e["event_type"] == "public_check"]
    require(len(checks) == 1 and checks[0]["ran"] is True and checks[0]["tampered_files"] == []
            and checks[0]["passed"] is public is trial["closeout"]["final_public"]
            and checks[0]["reason"] == ("pytest_passed" if public else "pytest_failed")
            and checks[0]["exit_code"] == (0 if public else 1), "独立公开检查缺失或判定不符")
    expected = {(False, None): "pytest_failed", (True, False): "hidden_tests_failed",
                (True, True): "public_and_hidden_passed"}
    require((public, hidden) in expected and trial["verifier_reason"] == expected[public, hidden]
            and trial["passed"] is (public and hidden is True), "公开、终审与双通过判定不符")
    return checks[0]


def audit_trial(traces: Path, trial: dict, outbound: dict, receipts: dict, ids: set[str]) -> tuple[dict, dict]:
    tid = trial["task_id"]
    source = ROOT / "benchmarks_general/v1/tasks" / tid
    task = load(source / "task.json")
    trace = traces / (trial["run_id"] + ".jsonl")
    events = load(trace, lines=True)
    require(task["task_id"] == tid and task["difficulty"] == trial["difficulty"]
            and trial["patch_error"] is None and trial["error"] is None and trial["tampered_files"] == []
            and Path(trial["trace_path"]).name == trace.name
            and all(e["run_id"] == trial["run_id"] for e in events)
            and events[0]["event_type"] == "run_started" and events[-1]["event_type"] == "run_finished"
            and not any(e["event_type"] in {"run_started", "run_finished"} for e in events[1:-1]),
            "轨迹边界或题号不符")
    config = validate_config(events[0]["payload"], task)
    public = check_outcome(events, trial)
    usage = reconcile_requests(events, trial, outbound, receipts, ids)
    candidate = check_candidate(traces, source, trial, public)
    edits = [e["step"] for e in events if e["event_type"] == "revision_changed"]
    return config, {
        "task_id": tid, "group": TASKS[tid], "task_digest": manifest_digest(task),
        "trace_digest": manifest_digest(events), "first_edit_step": edits[0] if edits else None,
        "stop_reason": trial["stop_reason"], "limit_reason": trial.get("limit_reason"),
        "passed": trial["passed"], "public_passed": trial["public_passed"], "hidden_passed": trial["hidden_passed"],
        "completed_and_passed": trial["passed"] and trial["stop_reason"] == "completed",
        "latency_sec": trial["latency_sec"], **usage, **candidate,
    }


def summarize(rows: list[dict]) -> dict:
    sums = (*TOKENS, "physical_requests", "blocked_requests", "plan_only_requests", "plan_only_tokens",
            "public_passed", "passed", "completed_and_passed")
    return {
        "trials": len(rows), **{key: sum(row[key] for row in rows) for key in sums},
        "unchanged": sum(not row["changed_files"] for row in rows),
        "changed_public_failed": sum(bool(row["changed_files"]) and not row["public_passed"] for row in rows),
        "hidden_failed": sum(row["hidden_passed"] is False for row in rows),
        "stop_reason_counts": dict(Counter(row["stop_reason"] for row in rows)),
        "limit_reason_counts": dict(Counter(row["limit_reason"] for row in rows if row["limit_reason"])),
        "cost_usd": round(sum(row["cost_usd"] for row in rows), 8),
        "latency_sec_sum": round(sum(row["latency_sec"] for row in rows), 3),
    }


def _build(root: Path) -> dict:
    report = load(root / "report.json")
    require(len(report["task_ids"]) == len(TASKS) and set(report["task_ids"]) == TASKS.keys()
            and re.fullmatch(r"[a-zA-Z0-9_-]+", report["eval_id"])
            and report["provider"] == "deepseek" and report["model"] == "deepseek-flash"
            and report["repeats"] == 1 and report["concurrency"] == 2 and report["use_mcp"] is False,
            "仅接受完整的单次开发集 Flash 记录")
    rows = index(load(root / "trials.jsonl", lines=True), "task_id", "试次")
    require(rows.keys() == TASKS.keys() and rows == index(report["trials"], "task_id", "报告"),
            "试次缺失、越界或与报告不符")
    for tid, row in rows.items():
        require(row["eval_id"] == report["eval_id"] and row["variant"] == "masking_on"
                and row["enable_observation_masking"] is True and row["trial_index"] == 1
                and row["run_id"] == f"{report['eval_id']}-masking_on-{tid}-t1", f"{tid} 试次标识不符")
    trials = [TrialResult.model_validate(t) for t in report["trials"]]
    require([summarize_variant("masking_on", True, trials).model_dump(mode="json")] == report["variants"],
            "逐题复算与报告统计不符")
    traces = root / "traces"
    require({p.name for p in traces.glob("*.jsonl")} == {r["run_id"] + ".jsonl" for r in rows.values()},
            "轨迹缺失或多余")
    outbound = index(load(root / "outbound.jsonl", lines=True), "item", "出站")
    receipts = index(load(root / "receipts.jsonl", lines=True), "item", "回执")
    require(outbound.keys() == receipts.keys(), "出站与回执编号不符")
    fingerprints = {
        "report": manifest_digest(report), "trials": manifest_digest(rows),
        "outbound": manifest_digest(outbound), "receipts": manifest_digest(receipts),
        "scoring_at_replay": {path.name: fingerprint(path.read_bytes()) for path in (
            ROOT / "src/agent_harness/evals/runner.py", ROOT / "src/agent_harness/loop/verifier.py",
            ROOT / "scripts/general_bench.py", Path(__file__),
        )},
    }
    ids: set[str] = set()
    results = []
    config = None
    for tid in TASKS:
        try:
            current, result = audit_trial(traces, rows[tid], outbound, receipts, ids)
            require(config is None or config == current, "题间配置不一致")
        except BaselineError as exc:
            raise BaselineError(f"{tid} {exc}") from None
        config = current
        results.append(result)
    summary = summarize(results)
    require(not outbound and not receipts and len(ids) == summary["physical_requests"], "存在未配对请求")
    return {
        "schema_version": 1, "summary": summary, "trials": results, "fingerprints": fingerprints,
        "groups": {g: summarize([r for r in results if r["group"] == g]) for g in ("general", "coding")},
        "config": {**config, "repeats": 1, "concurrency": 2, "rates_usd_per_million": RATES},
    }


def build_baseline(run_dir: Path) -> dict:
    try:
        root = run_dir.resolve(strict=True)
        require(not {part.casefold() for part in root.parts} & {".private", "hidden_tests", "general-holdout"},
                "只接受公开开发集运行记录")
        return _build(root)
    except BaselineError:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, subprocess.SubprocessError) as exc:
        raise BaselineError(f"记录缺失、格式错误或候选核验失败（{type(exc).__name__}）") from None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="开发集运行记录目录")
    parser.add_argument("--output", type=Path, help="新建脱敏 JSON 文件，不覆盖已有文件，默认输出到终端")
    args = parser.parse_args()
    try:
        result = build_baseline(args.run_dir)
        text = json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
        if args.output:
            require(not args.output.resolve().is_relative_to(args.run_dir.resolve()), "不能覆盖原记录目录")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(text + "\n")
            print(json.dumps(result["summary"], sort_keys=True))
        else:
            print(text)
    except BaselineError as exc:
        parser.error(str(exc))
    except FileExistsError:
        parser.error("输出文件已存在，拒绝覆盖")
    except OSError:
        parser.error("无法保存脱敏基线文件")


if __name__ == "__main__":
    main()

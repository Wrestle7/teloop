"""按整组、分层或单题汇总同一份已验证的冻结评分。"""
from collections import Counter
from decimal import Decimal
from math import ceil
from statistics import median

from scripts.frozen_statistics import METRICS
from scripts.study_report import require


def _ratio(numerator, denominator):
    return numerator / denominator if numerator is not None and denominator else None


def _distribution(values: list) -> dict:
    known = sorted(v for v in values if v is not None)
    return dict(observed=len(known), p50=median(known) if known else None,
                p95=known[ceil(len(known) * .95) - 1] if known else None)


def _sum_known(values: list, key: str):
    known = [v for v in values if v is not None]
    if not known:
        return None
    if key.endswith("_usd"):
        return float(sum(Decimal(str(v)) for v in known))
    return sum(known)


def _ledger(items: list[dict]) -> dict:
    """保留能核对的各项小计。任一缺口都会使整批的全额与单位成本不可计算。"""
    complete = all(u["complete"] is True and u["total_tokens"] is not None
                   and u["total_cost_usd"] is not None and u["reserved_cost_usd"] == 0
                   and u["unknown_requests"] == u["missing_usage_requests"] == 0 for u in items)
    fields = ("known_tokens", "known_cost_usd", "reserved_cost_usd", "physical_requests",
              "unknown_requests", "missing_usage_requests", "prompt_tokens", "completion_tokens",
              "cached_prompt_tokens", "steps", "retries", "total_tokens", "total_cost_usd")
    totals, missing = {}, {}
    for key in fields:
        values = [item[key] for item in items]
        if None in values:
            missing[key] = values.count(None)
        totals[key] = _sum_known(values, key) if complete or not key.startswith("total_") else None
    return dict(**totals, complete=complete, entries=len(items), unobserved=missing)


def _node_counts(mappings: list) -> dict:
    totals = Counter()
    for values in mappings:
        if values is not None:
            totals.update({key: n for key, n in values.items() if n is not None})
    return dict(observed=sum(v is not None for v in mappings), counts=dict(totals))


def _usage(rows: list[dict], deliveries: int) -> dict:
    records = [r["usage"] for r in rows]
    usage = _ledger(records)
    nodes = sorted({node for r in records for node in r["by_node"]})
    usage["by_node"] = {key: _ledger([r["by_node"][key] for r in records if key in r["by_node"]])
                        for key in nodes}
    usage["model_status"] = dict(Counter(r["model_status"] for r in records))
    usage["model_counts"] = _node_counts([r["model_counts"] for r in records])["counts"]
    usage["trials_with_requests"] = sum((r["physical_requests"] or 0) > 0 for r in records)
    usage["tokens_per_delivery"] = _ratio(usage["total_tokens"], deliveries)
    usage["cost_per_delivery_usd"] = _ratio(usage["total_cost_usd"], deliveries)
    return usage


def _process(rows: list[dict]) -> dict:
    """缺少直接证据时报告覆盖数，不能把触发、引用通过和实际采纳合并。"""
    records = [r["process"] for r in rows]
    result = dict(first_edit_step=_distribution([r["first_edit_step"] for r in records]))
    for key in ("no_edit", "explore_triggered", "review_triggered", "explore_adopted", "review_adopted",
                "tokens_after_stable_pass", "repeat_checks", "review_extra_checks", "proactive_checks",
                "coverage_checks", "public_checks", "self_checks", "revision", "attempts", "observed",
                "rejected", "conflicts", "current_references"):
        observed = [r[key] for r in records if r.get(key) is not None]
        result[key] = dict(observed=len(observed), known_sum=sum(observed) if observed else None)
        if key == "no_edit":
            result[key]["rate"] = _ratio(sum(observed), len(rows)) if len(observed) == len(rows) else None
    for key in ("accepted_by_node", "skipped"):
        result[key] = _node_counts([r[key] for r in records])
    return result


def summarize(rows: list[dict]) -> dict:
    """分母为这一组全部分配，仅错交占正常交卷数另报一个条件比例。"""
    n = len(rows)
    require(n, "空分组无法计分")
    count = {key: sum(r[key] for r in rows) for key in METRICS}
    submitted = sum(r["stop_reason"] == "completed" for r in rows)
    limits = Counter(r["limit_reason"] or r["stop_reason"] for r in rows if r["usable_limit"])
    uncertainty = Counter(reason for r in rows for reason in r["uncertainty"])
    return dict(n=n, counts=count, rates={key: value / n for key, value in count.items()},
                submitted=submitted, wrong_per_submitted=_ratio(count["wrong_delivery"], submitted),
                states=dict(Counter(r["state"] for r in rows)),
                stop_reasons=dict(Counter(r["stop_reason"] for r in rows if r["stop_reason"])),
                limit_reasons=dict(Counter(r["limit_reason"] for r in rows if r["limit_reason"])),
                usable_limit_reasons=dict(limits), uncertain=sum(bool(r["uncertainty"]) for r in rows),
                uncertainty=dict(uncertainty), usage=_usage(rows, count["replay_delivery"]),
                latency_sec=_distribution([r["latency_sec"] for r in rows]), process=_process(rows))


def tables(plan: dict, rows: list[dict]) -> dict:
    """先核分配全集和唯一身份，避免删去一整题后各组仍能配对。"""
    keys = ("task_id", "variant", "trial_index", "run_id", "stratum")
    assigned = {tuple(a[k] for k in keys) for a in plan["assignments"]}
    require(len(assigned) == len(plan["assignments"]) == len(rows) == len({r["run_id"] for r in rows})
            and assigned == {tuple(r[k] for k in keys) for r in rows}, "分配和评分缺失或重复")
    by_arm, by_task, by_stratum = {}, {}, {}
    for variant in plan["arms"]:
        group = [r for r in rows if r["variant"] == variant]
        by_arm[variant] = summarize(group)
        for name in sorted({r["stratum"] for r in group}):
            by_stratum.setdefault(name, {})[variant] = summarize([r for r in group if r["stratum"] == name])
        for task in sorted({r["task_id"] for r in group}):
            trials = sorted((r for r in group if r["task_id"] == task), key=lambda r: r["trial_index"])
            require([r["trial_index"] for r in trials] == list(range(1, plan["repeats"] + 1)),
                    "逐题重复编号不完整")
            summary = summarize(trials)
            summary["stratum"] = trials[0]["stratum"]
            summary["run_ids"] = [r["run_id"] for r in trials]
            by_task.setdefault(task, {})[variant] = summary
    return dict(by_arm=by_arm, by_task=by_task, by_stratum=by_stratum)

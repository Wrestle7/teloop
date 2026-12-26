"""固定重复数的二值配对统计。新批次和归档校准共用同一套分层计算。"""
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
import json
from math import comb
from pathlib import Path
from random import Random

from scripts.study_report import require, verify_export


METRICS = ("double_pass", "normal_delivery", "replay_delivery", "usable_limit", "wrong_delivery")
DIAGNOSTIC = ("A-current", "B-A", "C-B", "D-C", "E-D", "E-C", "F-C", "G-E", "G-F", "G-C")
HISTORY = Path(__file__).resolve().parents[1] / "benchmarks_real" / "results" / "20261214"
SEED = 20261214
DRAWS = 10_000


def _percentiles(weights: Counter) -> list[int]:
    """离散经验分布的左分位数，分别取累计概率首次达到 1/40 和 39/40 的点。"""
    total, partial, result = weights.total(), 0, []
    for value, count in sorted(weights.items()):
        partial += count
        if not result and partial * 40 >= total:
            result.append(value)
        if partial * 40 >= 39 * total:
            return [*result, value]
    raise ValueError("没有配对样本")


def exact_interval(strata: dict[str, list[int]]) -> list[int]:
    """每层保留原题数。整数权重是有序重抽序列的重数，最后统一除以总配对数。"""
    distribution = Counter({0: 1})
    for values in strata.values():
        histogram = Counter(values)
        for _ in values:
            updated = Counter()
            for score, weight in distribution.items():
                for delta, multiplicity in histogram.items():
                    updated[score + delta] += weight * multiplicity
            distribution = updated
    return _percentiles(distribution)


def monte_carlo_interval(strata: dict[str, list[int]]) -> list[int]:
    """仅用作历史方法对照。固定顺序和随机种子，不用于正式发布。"""
    rng = Random(SEED)
    samples = Counter(sum(sum(rng.choices(v, k=len(v))) for v in strata.values()) for _ in range(DRAWS))
    return _percentiles(samples)


def _mcnemar(wins: int, losses: int) -> dict:
    n = wins + losses
    tail = sum(comb(n, i) for i in range(min(wins, losses) + 1))
    return dict(discordant=n, p_two_sided=min(1.0, 2 * tail / (1 << n)))


def _summarize_deltas(values) -> dict:
    return dict(wins=sum(x > 0 for x in values), losses=sum(x < 0 for x in values),
                ties=sum(x == 0 for x in values))


def paired_effect(rows: list[dict], coefficients: dict[str, int], metric: str, repeats: int,
                  *, compare_methods: bool = False) -> dict:
    """按题号、重复编号做配对。缺档槽位必须由评分器按分配显式保留。"""
    require(sorted(coefficients.values()) in ([-1, 1], [-1, -1, 1, 1]), "配对系数不合法")
    require(type(repeats) is int and repeats > 0, "重复数不合法")
    pairs, layer = {}, {}
    for row in rows:
        arm = row["variant"]
        if arm not in coefficients:
            continue
        task, index, stratum = row["task_id"], row["trial_index"], row["stratum"]
        require(stratum in {"single", "cross"} and layer.setdefault(task, stratum) == stratum,
                "配对题目的分层有变")
        require(type(index) is int and 1 <= index <= repeats and type(row[metric]) is bool,
                "重复编号或二值指标无效")
        slot = pairs.setdefault((task, index), {})
        require(arm not in slot, "同一分配重复计分")
        slot[arm] = row[metric]
    require(pairs and len(pairs) == len(layer) * repeats and
            all(slot.keys() == coefficients.keys() for slot in pairs.values()), "缺少同题同编号配对")

    task_samples, trial_samples, by_task = {}, {}, {}
    for task in sorted(layer):
        net = [sum(weight * pairs[task, i][arm] for arm, weight in coefficients.items())
               for i in range(1, repeats + 1)]
        task_samples.setdefault(layer[task], []).append(sum(net))
        trial_samples.setdefault(layer[task], []).extend(net)
        by_task[task] = net
    n = len(pairs)
    numerator = sum(sum(v) for v in task_samples.values())
    bounds = exact_interval(task_samples)
    signs = _summarize_deltas([x for values in trial_samples.values() for x in values])
    result = dict(tasks=len(layer), pairs=n, repeats=repeats, numerator=numerator, delta=numerator / n,
                  ci95_numerator=bounds, ci95=[x / n for x in bounds],
                  strata={k: len(v) for k, v in task_samples.items()}, by_task=by_task,
                  pair_counts=signs, task_counts=_summarize_deltas([sum(v) for v in by_task.values()]))
    if repeats == 1 and len(coefficients) == 2:
        result["mcnemar"] = _mcnemar(signs["wins"], signs["losses"])
    if compare_methods:
        result["mc_task_ci95"] = [x / n for x in monte_carlo_interval(task_samples)]
        result["exact_trial_ci95"] = [x / n for x in exact_interval(trial_samples)]
    return result


def comparisons(plan: dict, rows: list[dict]) -> dict:
    if plan["mode"] == "diagnostic":
        labels = DIAGNOSTIC
    else:
        labels = [f"{plan['candidate']}-{other}" for other in ("current", plan["control"]) if other]
    contrasts = {}
    for label in labels:
        candidate, baseline = label.split("-")
        contrasts[label] = {candidate: 1, baseline: -1}
    if plan["mode"] == "diagnostic":
        contrasts["G-E-F+C"] = {"G": 1, "E": -1, "F": -1, "C": 1}
    return {
        label: {metric: paired_effect(rows, coefficients, metric, plan["repeats"]) for metric in METRICS}
        for label, coefficients in contrasts.items()
    }


def history() -> dict:
    """先按原规则复算 450 条，再在每一批真实仓库题内部比较历史双测和正常交付。"""
    from scripts.frozen_protocol import archive

    with redirect_stdout(StringIO()):
        verify_export(HISTORY)
    records = json.loads((HISTORY / "trials.json").read_text(encoding="utf8"))
    studies = json.loads((HISTORY / "studies.json").read_text(encoding="utf8"))
    # 受信任的公开归档会逐项核对 validation.json 的原始提交与参考改动。
    tasks = archive("diagnostic")["tasks"]
    strata = {task: "single" if len(item["changed"]) == 1 else "cross" for task, item in tasks.items()}
    require(len(records) == 450 and len(studies) == 15 and Counter(strata.values()) == {"single": 15, "cross": 5},
            "历史归档或参考改动分层不完整")
    included, excluded = {}, {}
    for name, study in studies.items():
        batch = [r for r in records if r["study"] == name]
        if not any(r["task"] in strata for r in batch):
            require(all(not r["task"].startswith("task_real_") for r in batch), "历史题目缺少参考分层")
            excluded[name] = len(batch)
            continue
        rows = [dict(task_id=r["task"], stratum=strata[r["task"]], trial_index=r["repeat"],
                     variant=r["variant"], passed=r["passed"], completed=r["completed"]) for r in batch]
        baseline, *others = study["arms"]
        repeats = max(row["trial_index"] for row in rows)
        included[name] = dict(n=len(rows), code_sha256=study["code_sha256"], comparisons={
            f"{variant}-{baseline}": {
                key: paired_effect(rows, {variant: 1, baseline: -1}, key, repeats, compare_methods=True)
                for key in ("passed", "completed")
            } for variant in others
        })
    return dict(source="20261214", verified=len(records), included=len(records) - sum(excluded.values()),
                excluded_small=excluded, seed=SEED, draws=DRAWS, studies=included)

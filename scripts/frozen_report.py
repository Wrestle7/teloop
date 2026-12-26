"""冻结实验的评分分发、离线复算和人工发布建议。不会更改运行配置。"""
import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from scripts.frozen_metrics import tables
from scripts.frozen_statistics import METRICS, comparisons, history
from scripts.study_report import require


AUTO = ("assignments_complete", "trace_complete", "usage_complete", "model_consistent",
        "unique_requests", "artifacts_bound", "replay_consistent", "checks_conclusive", "configuration_bound")
MANUAL = ("no_unauthorized_writes", "no_blind_leakage", "no_duplicate_billing", "replay_consistent")
ENGINEERING = tuple(f"T{i:02d}" for i in range(1, 15))
BLOCKERS = {
    "blind_experiment": "当前批次未进入正式盲测",
    "recorded": "存在未执行、缺档或中断的分配",
    "actual_model": "部分试次无实测请求，或返回模型缺失、为别名或发生偏移",
    "complete_usage": "用量、费用或预留仍有未决项",
    "conclusive": "部分终验结论尚不确定",
    "automatic": "自动核验未全部通过",
    "independent_review": "人工审查尚未全部确认",
    "primary": "候选与当前默认的主比较未达标或尚未进行",
    "collaboration": "去协作的独立对照缺失或未达标",
}
GATE_LABELS = {
    "same_denominator": "同一分母",
    "positive_lower_bound": "可回放交付率差的区间下界大于零",
    "wrong_rate_not_higher": "错交率不升",
    "deliveries_on_both_sides": "双方均有可回放交付",
    "tokens_per_delivery_not_higher": "每次可回放交付的 Token 不升",
}


def _unique_keys(pairs):
    values = dict(pairs)
    require(len(values) == len(pairs), "审查字段重复")
    return values


def _review(path: Path | None, digest: str) -> dict:
    """只允许固定结论，不将人工说明、原始路径或附件文本写入统计。"""
    data = {}
    if path is not None:
        data = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=_unique_keys)
        require(isinstance(data, dict) and data.keys() <= {"scores_digest", "checks", "engineering"}
                and data.get("scores_digest") == digest, "人工审查未绑定本次评分")
    result = {}
    for section, keys in (("checks", MANUAL), ("engineering", ENGINEERING)):
        values = data.get(section, {})
        require(isinstance(values, dict) and values.keys() <= set(keys)
                and all(value is None or type(value) is bool for value in values.values()), "人工审查项不合法")
        result[section] = {key: values.get(key) for key in keys}
    return result


def _gate(candidate: str, baseline: str, groups: dict, effects: dict) -> dict:
    """分别判断主比较与去协作比较。整数交叉相乘避免四舍五入放宽门槛。"""
    label = f"{candidate}-{baseline}"
    if label not in effects or candidate not in groups or baseline not in groups:
        return dict(comparison=label, available=False, passed=False)
    left, right = groups[candidate], groups[baseline]
    lt, rt = left["usage"]["total_tokens"], right["usage"]["total_tokens"]
    ls, rs = left["counts"]["replay_delivery"], right["counts"]["replay_delivery"]
    effect = effects[label]["replay_delivery"]
    checks = dict(
        same_denominator=left["n"] == right["n"] == effect["pairs"],
        positive_lower_bound=effect["ci95_numerator"][0] > 0,
        wrong_rate_not_higher=left["counts"]["wrong_delivery"] * right["n"]
                              <= right["counts"]["wrong_delivery"] * left["n"],
        deliveries_on_both_sides=ls > 0 and rs > 0,
        tokens_per_delivery_not_higher=(lt * rs <= rt * ls if ls and rs and lt is not None and rt is not None
                                        else None),
    )
    return dict(comparison=label, available=True, checks=checks, passed=all(v is True for v in checks.values()))


def _release(plan: dict, integrity: dict, review: dict, groups: dict, effects: dict) -> dict:
    candidate = plan["candidate"]
    collaboration = candidate in ("D", "E", "F", "G")
    primary = _gate(candidate, "current", groups, effects) if candidate else None
    control = _gate(candidate, "C", groups, effects) if collaboration else None
    checks = dict(
        blind_experiment=plan["mode"] == "blind" and plan["purpose"] == "experiment",
        recorded=all(g["states"] == {"recorded": g["n"]} for g in groups.values()),
        actual_model=all(g["usage"]["model_status"] == {"exact": g["n"]}
                         and g["usage"]["trials_with_requests"] == g["n"] for g in groups.values()),
        complete_usage=all(g["usage"]["complete"] for g in groups.values()),
        conclusive=all(g["uncertain"] == 0 for g in groups.values()),
        automatic=all(integrity.get(k) is True for k in AUTO) and all(v is True for v in integrity.values()),
        independent_review=all(review["checks"][k] is True for k in MANUAL),
        primary=bool(primary and primary["passed"]),
        collaboration=(plan["control"] == "C" and control["passed"]) if collaboration else None,
    )
    approved = all(value is True for key, value in checks.items() if key != "collaboration" or collaboration)
    return dict(engineering=review["engineering"], checks=checks, primary=primary, collaboration=control,
                recommend_default=approved, recommend_collaboration=approved and collaboration)


def _recompute(run: Path, review: Path | None) -> dict:
    from scripts.frozen_score import load_scores

    scores = load_scores(run / "scores.json")
    plan, rows = scores["plan"], scores["rows"]
    audit = _review(review, scores["digest"])
    metrics = tables(plan, rows)
    effects = comparisons(plan, rows)
    identity = {k: plan[k] for k in ("eval_id", "mode", "purpose", "arms", "model", "repeats",
                                      "candidate", "control", "protocol_digest", "suite_digest", "source_digest",
                                      "request_ceiling", "budget_usd")}
    release = _release(plan, scores["integrity"], audit, metrics["by_arm"], effects)
    role = plan["mode"] if plan["purpose"] == "experiment" else "protocol_check"
    return dict(version=1, scores_digest=scores["digest"], plan=identity, assignments=len(rows), role=role,
                integrity=scores["integrity"], manual_checks=audit["checks"], **metrics,
                comparisons=effects, release=release)


def _number(value):
    return "—" if value is None else f"{value:,.8f}".rstrip("0").rstrip(".")


def _line(label: str, group: dict) -> str:
    counts, usage = group["counts"], group["usage"]
    numbers = (group["n"], counts["double_pass"], counts["normal_delivery"], counts["replay_delivery"],
               counts["usable_limit"], counts["wrong_delivery"], group["submitted"], group["uncertain"],
               usage["total_tokens"], usage["tokens_per_delivery"], usage["cost_per_delivery_usd"])
    return "| " + label + " | " + " | ".join(_number(x) for x in numbers) + " |"


def _table(title: str, rows: list[str]) -> list[str]:
    return ["", f"## {title}", "",
            "| 范围及组别 | 分配 | 双测 | 正常交付 | 可回放 | 到限可用 | 错交 | 正常交卷 | 不确定 | 总 Token | Token/交付 | 美元/交付 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|", *rows]


def _rates(groups: dict) -> list[str]:
    rows = ["", "## 逐组比例和墙钟时间", "",
            "| 组别 | 双测 | 正常交付 | 可回放 | 到限可用 | 错交 | 错交/正常交卷 | P50 秒 | P95 秒 | 计时数 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for arm, group in groups.items():
        rates = [group["rates"][key] for key in METRICS] + [group["wrong_per_submitted"]]
        cells = ["—" if value is None else f"{value:.2%}" for value in rates]
        cells.extend(_number(group["latency_sec"][key]) for key in ("p50", "p95", "observed"))
        rows.append(f"| {arm} | " + " | ".join(cells) + " |")
    return rows


def _markdown(report: dict) -> str:
    plan, release = report["plan"], report["release"]
    lines = ["# 冻结对照统计", "",
             f"模式 `{plan['mode']}`，用途 `{plan['purpose']}`，共 {report['assignments']} 个分配，每题每组 {plan['repeats']} 次。",
             f"评分摘要 `{report['scores_digest']}`。", ""]
    if plan["purpose"] != "experiment":
        lines.append("**仅用于核对流程。预演和未执行槽位的数字不能用来估计模型效果。**")
    elif plan["mode"] == "diagnostic":
        lines.append("**仅用于旧题诊断。选定候选后另行盲测。**")
    lines.extend(["", "## 发布判断", ""])
    if release["recommend_default"]:
        lines.append(f"候选 {plan['candidate']} 通过本次效果与安全门槛，可建议采用。程序不修改默认开关。")
    else:
        lines.append("保留现有默认配置和显式协作开关。未通过或待核的条件如下。")
    lines.append("")
    lines.extend(f"- {BLOCKERS[key]}。" for key, ok in release["checks"].items() if ok is False)
    for gate in (release["primary"], release["collaboration"]):
        if gate and gate["available"]:
            blocked = [GATE_LABELS[k] for k, status in gate["checks"].items() if status is not True]
            detail = "未满足或无法核实“" + "”、“".join(blocked) + "”" if blocked else "各项均满足"
            lines.extend(["", f"{gate['comparison']} {detail}。"])
    for name, checks in (("自动核验", report["integrity"]), ("人工审查", report["manual_checks"]),
                         ("工程验收", release["engineering"])):
        findings = []
        for status, label in ((True, "通过"), (False, "失败"), (None, "待核")):
            items = sorted(key for key, value in checks.items() if value is status)
            if items:
                findings.append(label + " " + "、".join(items))
        lines.extend(["", f"{name}，" + "。".join(findings) + "。"])
    lines.extend(["", "各项计数均保留全部分配。正常交卷按 completed 计数，错交另在 JSON 报告中给出占正常交卷数的比例。"
                  "缺少用量或零交付时，相应的不可计算数值以“—”标记。"])
    lines += _table("逐组计数", [_line(k, g) for k, g in report["by_arm"].items()])
    lines += _rates(report["by_arm"])
    lines.extend(["", "## 用量与未决风险", "",
                  "下表仅合计有记录的笔数和按冻结费率估算的金额。缺档部分未知，风险预留单列。", "",
                  "| 组别 | 已核 Token | 已核美元 | 物理请求 | 未决请求 | 未报用量 | 风险预留美元 | 缺档 | 中断 |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|"])
    for arm, g in report["by_arm"].items():
        values = [g["usage"][k] for k in ("known_tokens", "known_cost_usd", "physical_requests",
                                          "unknown_requests", "missing_usage_requests", "reserved_cost_usd")]
        values += [g["states"].get(k, 0) for k in ("missing", "interrupted")]
        lines.append(f"| {arm} | " + " | ".join(_number(x) for x in values) + " |")
    title = "可回放交付率的配对差" if report["role"] != "protocol_check" else "配对计算预演（无模型效果结论）"
    lines.extend(["", f"## {title}", "",
                  "先按题号和重复编号做差，按题聚合后在各层内有放回重抽。区间为有限经验分布的离散分位数。",
                  "", "| 比较 | 题数 | 配对数 | 差值（百分点） | 95% 区间（百分点） |",
                  "|---|---:|---:|---:|---:|"])
    for label, effects in report["comparisons"].items():
        e = effects["replay_delivery"]
        low, high = e["ci95"]
        lines.append(f"| {label} | {e['tasks']} | {e['pairs']} | {e['delta'] * 100:+.3f} | "
                     f"[{low * 100:+.3f}, {high * 100:+.3f}] |")
    for title, field in (("参考改动分层", "by_stratum"), ("逐题计数", "by_task")):
        lines += _table(title, [_line(f"{key} / {arm}", g) for key, groups in report[field].items()
                               for arm, g in groups.items()])
    lines.extend(["", "逐项失败、用量、触发、采纳、时间分位数和配对差见 `report.json`。"
                  "按逐题的 `run_ids` 回查 `scores.json` 中每次分配及证据。", ""])
    return "\n".join(lines)


def _files(data: dict) -> dict:
    return {"report.json": json.dumps(data, allow_nan=False, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            "report.md": _markdown(data)}


def report(run: Path, *, review: Path | None = None) -> dict:
    data = _recompute(run, review)
    for name, content in _files(data).items():
        with NamedTemporaryFile(mode="w", encoding="utf8", newline="\n", dir=run, delete=False) as stream:
            stream.write(content)
        Path(stream.name).replace(run / name)
    return data


def verify(run: Path, *, review: Path | None = None) -> dict:
    data = _recompute(run, review)
    for name, expected in _files(data).items():
        path = run / name
        require(not path.is_symlink() and path.read_text(encoding="utf8") == expected, f"{name} 与复算不一致")
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scripts.study_report frozen", description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    scoring = sub.add_parser("score", help="在干净基线上独立评分，写入 scores.json")
    scoring.add_argument("--run", required=True, type=Path)
    scoring.add_argument("--suite", required=True, type=Path)
    for name, description in (("report", "生成逐题统计和发布建议"), ("verify", "纯离线复算并核对两份报告")):
        action = sub.add_parser(name, help=description)
        action.add_argument("--run", required=True, type=Path)
        action.add_argument("--review", type=Path, help="与本次评分摘要绑定的独立人工审查 JSON")
    sub.add_parser("history", help="用原 450 条历史核对统计方法，不评估新策略")
    args = parser.parse_args(argv)
    if args.action == "history":
        print(json.dumps(history(), ensure_ascii=False, indent=2))
    elif args.action == "score":
        from scripts.frozen_score import score_batch
        result = score_batch(args.run, args.suite)
        print("独立评分完成", len(result["rows"]), "个分配，评分摘要", result["digest"])
    else:
        result = (verify if args.action == "verify" else report)(args.run, review=args.review)
        print("已离线复算" if args.action == "verify" else "已生成报告", result["assignments"], "个分配，",
              "达到建议门槛" if result["release"]["recommend_default"] else "保留现有默认配置")


if __name__ == "__main__":
    main()

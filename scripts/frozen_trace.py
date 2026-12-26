"""逐次核对真实请求、在线检查和终态。只导出摘要、枚举和计数。"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re

from agent_harness.closeout import CloseoutState
from agent_harness.config import AgentConfig, public_model_id
from agent_harness.evals.runner import TrialResult
from agent_harness.sandbox.patch import candidate_id, manifest_digest
from agent_harness.schemas import BudgetState, StopReason, TokenUsage, TraceEvent
from scripts.frozen_protocol import config_for, expected_runtime
from scripts.frozen_replay import Checklist, digest
from scripts.paired_effects import audit_trace
from scripts.study_report import request_metrics, require, trace_events


_ASSISTANTS = ("explorer", "explore_a", "explore_b", "review")
_SUMMARY = ("steps", "physical_requests", "unknown_requests", "missing_usage_requests",
            "prompt_tokens", "completion_tokens", "cached_prompt_tokens", "retries", "reserved_cost_usd")


class TraceProblem(ValueError):
    """给评分器固定的归因，不把不受信任的轨迹字段或异常正文写入成绩。"""


def _costs(metrics: dict, reconciled: bool) -> dict:
    complete = (reconciled and metrics["unknown_requests"] == metrics["missing_usage_requests"] == 0
                and metrics["reserved_cost_usd"] == 0)
    return dict(**{k: metrics[k] for k in _SUMMARY}, complete=complete,
                known_tokens=metrics["total_tokens"], known_cost_usd=metrics["total_cost_usd"],
                total_tokens=metrics["total_tokens"] if complete else None,
                total_cost_usd=metrics["total_cost_usd"] if complete else None)


def project_usage(metrics: dict, models: Counter) -> dict:
    """账本记录齐全仍可能存在未决费用。整笔用量和可核对的小计分别给出。"""
    result = _costs(metrics, metrics["complete"])
    result["by_node"] = {n: _costs(entry, metrics["complete"]) for n, entry in metrics["by_node"].items()}
    status = next((s for s in ("mismatch", "alias", "unknown", "exact") if models[s]),
                  "unknown" if metrics["physical_requests"] else "no_requests")
    result.update(model_status=status, model_counts=dict(models))
    return result


def _charge(config: AgentConfig, payload: dict, entry: dict, aliases: list[str]) -> str:
    usage = TokenUsage.model_validate(payload["usage"])
    served = public_model_id(usage.served_model)
    require(payload["requested_model"] == config.model and payload["model_mismatch"] is (
        served != config.model if served else None), "模型身份与返回偏差标志不一致")
    require(0 <= usage.cached_prompt_tokens <= usage.prompt_tokens <= entry["input_bound"]
            and usage.completion_tokens <= entry["output_limit"]
            and usage.total_tokens == usage.prompt_tokens + usage.completion_tokens
            and usage.cost_usd == config.estimate_cost_usd(
                usage.prompt_tokens, usage.completion_tokens, usage.cached_prompt_tokens)
            and usage.cost_cny is None
            and ((usage.total_tokens > 0) == usage.reported), "实际用量、缓存或冻结费率不符")
    status = ("unknown" if not served else "exact" if served == config.model
              else "alias" if served in aliases else "mismatch")
    entry.update(model_status=status, reported=usage.reported, prompt_tokens=usage.prompt_tokens,
                 completion_tokens=usage.completion_tokens, cached_prompt_tokens=usage.cached_prompt_tokens,
                 total_tokens=usage.total_tokens, cost_usd=usage.cost_usd)
    return status


def _reserve(config: AgentConfig, node: str) -> tuple[int, float]:
    output = config.max_output_tokens
    if node != "main":
        output = min(output, config.assistant_max_output_tokens)
    reserve = max(config.estimate_cost_usd(config.input_bound, output, cached)
                  for cached in (0, config.input_bound))
    return output, reserve


def account(events: list[TraceEvent], config: AgentConfig, aliases: list[str],
            budget: dict | None) -> tuple[dict | None, list[dict]]:
    """核对逐笔状态机、重试、实际服务模型、缓存单价、预留和根预算。"""
    metrics = request_metrics(events, budget)
    if metrics is None:
        return None, []
    models = Counter()
    records = {}
    sent = 0
    for event in events:
        if not event.event_type.startswith("request_"):
            continue
        phase = event.event_type.removeprefix("request_")
        p = event.payload
        key = digest(p["request_id"].encode())
        if phase == "reserved":
            require(key not in records, "同一物理请求重复预留")
            output, reserve = _reserve(config, p["node"])
            require(p["pricing_digest"] == config.pricing_digest and p["input_bound"] == config.input_bound
                    and p["output_limit"] == output and reserve == p["reserve_usd"]
                    and re.fullmatch("[0-9a-f]{64}", p["input_digest"]), "预留与冻结配置不符")
            records[key] = dict(id=key, node=p["node"], step=event.step, attempt=p["attempt"], phases=[],
                                retry_of=digest(p["retry_of"].encode()) if p.get("retry_of") else None,
                                pricing_digest=config.pricing_digest, input_digest=p["input_digest"],
                                reserve_usd=reserve, input_bound=config.input_bound, output_limit=output)
        entry = records[key]
        require(phase not in entry["phases"], "同一物理请求重复记账")
        entry["phases"].append(phase)
        if phase == "sent":
            sent += 1
            require(p["physical_requests"] == sent, "累计物理请求数与实际发送不符")
        elif phase == "settled":
            models[_charge(config, p, entry, aliases)] += 1
        elif phase == "released":
            require(p["reason"] == ("confirmed_unbilled" if "sent" in entry["phases"] else "before_send"),
                    "未知计费请求不得释放")
    require(sent == metrics["physical_requests"] <= config.request_limit and
            metrics["steps"] <= config.max_steps and
            round(metrics["total_cost_usd"] + metrics["reserved_cost_usd"], 8) <= config.max_cost_usd,
            "超过本试次物理请求、逻辑步或风险上限")
    if budget:
        unknown = {k for k, r in records.items() if r["phases"][-1] in {"sent", "unknown"}}
        require(unknown == {digest(x.encode()) for x in budget["unknown_request_ids"]}
                and not budget["unpriced_requests"]
                and all(entry["phases"][-1] != "reserved" for entry in records.values()),
                "终态存在未核对的预留或未决身份")
    usage = project_usage(metrics, models)
    return usage, list(records.values())


def _check_nodes(events: list[TraceEvent], directory: Path, runtime: dict, run_id: str) -> None:
    enabled = {"main"}
    if runtime["explore"]:
        enabled.add("explorer")
    if runtime.get("explore_team"):
        enabled.update(("explore_a", "explore_b", "join"))
    if runtime.get("review_diff"):
        enabled.add("review")
    single = trace_events(directory, run_id, child="explorer")
    handoffs = [e.payload for e in events if e.event_type == "explorer_finished"]
    require(len(handoffs) == int("explorer" in enabled)
            and handoffs == [e.payload for e in single if e.event_type == "explorer_finished"],
            "单助手交接与实际子轨迹不符")
    for node in _ASSISTANTS:
        if node not in enabled:
            require(not trace_events(directory, run_id, child=node), "未配置的助手产生了轨迹")
    charges = {}
    for event in events:
        p, kind = event.payload, event.event_type
        if kind.startswith(("node_", "request_")) or kind in {"team_joined", "review_finished"}:
            require(p["node"] in enabled, "未开启的节点留下了调用记录")
        if kind == "request_settled" and p["node"] in {"main", "explorer"}:
            charges[p["node"], event.step] = p["usage"]
        if kind == "tool_result" and p["ok"]:
            require(p["name"] in runtime["permissions"], "成功使用了清单外工具")
    for node, stream in (("main", events), ("explorer", single)):
        for event in stream:
            if event.event_type == "llm_response":
                require(charges.pop((node, event.step), None) == event.payload["usage"],
                        "主循环或单助手响应未对应本节点的唯一结算")
    require(not charges, "存在没有对应响应的结算")


def _validate_guard(events: list[TraceEvent], config: AgentConfig, budget: BudgetState,
                    stop: str, limit: str | None) -> None:
    """区分主循环实际停止和助手因预留不足而跳过。费用按下一笔主调用所需的预占核对。"""
    guards = [e.payload for e in events if e.event_type == "guardrail_triggered"]
    require(guards and guards[-1].get("limit_reason") == limit, "缺少限额或循环保护记录")
    guard = guards[-1]
    if stop == "loop_detected":
        require(guard["reason"] == stop and limit is None, "循环保护与停止记录不符")
    elif stop == "max_steps":
        require(guard["reason"] == stop and limit == "step_limit"
                and guard["steps_used"] == budget.steps_used == config.max_steps, "步数上限尚未耗尽")
    else:
        if guard["reason"] == "max_cost":
            require(limit == "cost_limit" and guard["total_cost_usd"] == budget.total_cost_usd
                    and budget.total_cost_usd >= config.max_cost_usd, "费用熔断与停止余额不符")
        else:
            require(guard["reason"] == limit and BudgetState.model_validate(guard["budget"]) == budget,
                    "准入失败与停止预算不符")
        if limit == "request_limit":
            require(budget.physical_requests == config.request_limit, "物理请求上限尚未耗尽")
        if limit == "cost_limit":
            available = round(config.max_cost_usd - budget.total_cost_usd - budget.reserved_cost_usd, 8)
            require(available < _reserve(config, "main")[1], "剩余额度仍可预占主请求")


def _validate_attempt(events: list[TraceEvent], task: dict, runtime: dict,
                      trial: TrialResult, config: AgentConfig) -> CloseoutState:
    starts = [e.payload for e in events if e.event_type == "run_started"]
    ends = [e for e in events if e.event_type == "run_finished"]
    require(len(starts) == len(ends) == 1 and ends[0] is events[-1] and
            not any(e.event_type in {"run_resumed", "response_recovered"} for e in events),
            "批次缺少唯一终态或混入其他尝试")
    start, end = starts[0], ends[0].payload
    require(manifest_digest(start["runtime"]) == manifest_digest(runtime)
            and digest(start["task"].encode()) == task["prompt_sha256"]
            and sorted(start["selected_tools"]) == runtime["tools"]
            and all(start[k] == runtime[k] for k in ("model", "provider", "retrieval"))
            and all(start.get(k, False) == runtime.get(k, False)
                    for k in ("explore", "explore_evidence", "explore_team", "review_diff"))
            and trial.difficulty == task["difficulty"] and not start["memory_enabled"]
            and not any(e.event_type == "memory_loaded" for e in events), "题面、分组或运行配置不符")
    budget = trial.budget
    require(budget is not None and BudgetState.model_validate(end["budget"]) == budget
            and trial.steps_used == ends[0].step == budget.steps_used
            and trial.total_tokens == trial.prompt_tokens + trial.completion_tokens == budget.total_tokens
            and trial.prompt_tokens == budget.prompt_tokens and trial.completion_tokens == budget.completion_tokens
            and trial.cost_usd == budget.total_cost_usd, "停止预算与试次不符")
    require(end["stop_reason"] == StopReason(trial.stop_reason).value
            and end.get("limit_reason") == trial.limit_reason, "停止原因与试次不符")
    require(trial.passed == bool(trial.public_passed and trial.hidden_passed is not False)
            and (trial.hidden_passed is None or trial.public_passed is True), "试次与公开、隐藏结论矛盾")
    state = CloseoutState.model_validate(end["closeout"])
    require(trial.closeout is not None and state.revision == trial.closeout.revision
            and state.evidence == trial.closeout.evidence and state.accepted is end["accepted"]
            and state.acceptance_reason == end["acceptance_reason"], "终态版本或逐项证据不符")
    if trial.stop_reason == "completed":
        submissions = [e.payload for e in events if e.event_type == "verifier_check"]
        require(state.accepted is True and submissions and submissions[-1]["passed"] is True
                and state.candidate_digest == submissions[-1]["candidate_digest"] == trial.candidate_digest
                and state.final_purpose == "submission" and trial.limit_reason is None,
                "缺少同一候选的正式交卷证据")
    if trial.stop_reason in {"max_steps", "max_cost", "loop_detected"}:
        _validate_guard(events, config, budget, trial.stop_reason, trial.limit_reason)
    return state


def _check_online(events: list[TraceEvent], task: dict, checks: Checklist, state: CloseoutState,
                  trial: TrialResult) -> None:
    fields = ("baseline_digest", "tests_digest", "environment_digest")
    require(trial.baseline_digest == task["baseline_digest"] and trial.hidden_digest == task["hidden_digest"]
            and trial.candidate_digest == candidate_id(trial.baseline_digest, trial.changes_digest)
            and trial.closeout.candidate_digest in (None, trial.candidate_digest),
            "终态基线、候选或隐藏摘要不符")
    last = {}
    coverage = None
    mappings = {item.id: item for item in checks.items}
    for event in events:
        p = event.payload
        if event.event_type == "coverage_check" and p["revision"] == state.revision:
            coverage = p["evidence"]
        if event.event_type == "public_check" and p["ran"]:
            require(all(p[k] == task[k] for k in fields)
                    and p["candidate_digest"] == candidate_id(task["baseline_digest"], p["changes_digest"])
                    and p["revision"] <= state.revision, "在线验收的候选、测试或环境不符")
            if p["revision"] == state.revision:
                require(p["candidate_digest"] == trial.candidate_digest, "同版公开检查使用了其他候选")
                last = p
    if state.final_public is not None and not state.public_denied and not state.tampered_files:
        require(last and last["passed"] == state.final_public == trial.public_passed
                and last["purpose"] == state.final_purpose, "公开终检没有绑定到停止版本")
    if coverage is not None or any(item.tests and item.status != "pending" for item in state.evidence.values()):
        require(coverage == {k: v.model_dump(mode="json") for k, v in state.evidence.items()},
                "逐项证据未对应当前版本的检查记录")
    for name, proof in state.evidence.items():
        item = mappings[name]
        require(proof.revision == state.revision and proof.tests == item.tests, "复用旧版必验清单")
        if proof.status == "pending" or not item.tests:
            continue
        require(all(getattr(proof, k) == task[k] for k in fields) and
                proof.candidate_digest == trial.candidate_digest and proof.changes_digest == trial.changes_digest
                and proof.mapping_digest == manifest_digest(item.model_dump(mode="json"))
                and tuple(c.node for c in proof.checks) == item.tests
                and all(c.expected == item.expected(c.node) for c in proof.checks), "逐项证明与终态不一致")
        if proof.status == "verified":
            require(all(c.reason == "passed" and sorted(c.observed) == sorted((n, "passed") for n in c.expected)
                        for c in proof.checks), "逐项通过缺少完整实例")


def process(events: list[TraceEvent], audit: dict, usage: dict, state: CloseoutState) -> dict:
    """触发按实际发送计，接纳的引用不推断为模型已采用的建议。"""
    edits, independent, seen = [], [], set()
    repeated = extra = self_checks = proactive = 0
    revision = 0
    review = False
    skipped = Counter()
    for index, event in enumerate(events):
        p, kind = event.payload, event.event_type
        if kind == "tool_result" and p["name"] in {"edit_file", "create_file"} and p["ok"]:
            edits.append(event.step)
        if kind == "revision_changed":
            revision += 1
            require(p["revision"] == revision and edits[-1] == event.step, "编辑序号或版本受损")
        if kind == "node_started" and p["node"] == "review":
            review = True
        if kind == "review_finished":
            review = False
        if kind == "node_skipped":
            skipped[p["node"]] += 1
        if kind == "explorer_finished" and not p["steps"]:
            skipped["explorer"] += 1
        if kind == "tool_result" and p["name"] == "run_pytest":
            self_checks += 1
        if kind not in {"public_check", "coverage_check"} or not p["ran"]:
            continue
        require(p["revision"] == revision, "检查引用了过期版本")
        key = (kind, revision)
        repeated += key in seen
        seen.add(key)
        extra += review
        if kind == "public_check":
            proactive += p["purpose"] == "proactive"
            if p["revision"] == state.revision and p["candidate_digest"] == state.candidate_digest:
                independent.append((index, p["passed"]))
    runs = Counter(e.event_type for e in events if e.event_type in {"public_check", "coverage_check"}
                   and e.payload["ran"])
    require(len(edits) == revision == state.revision and proactive == state.proactive_runs
            and runs["public_check"] == state.public_runs and runs["coverage_check"] == state.coverage_runs,
            "缺少工具回执或独立检查记录")
    stable = None
    if independent and usage["complete"] and state.final_public is True:
        last_failure = max((i for i, passed in independent if not passed), default=-1)
        first = next((i for i, passed in independent if i > last_failure and passed), None)
        if first is not None:
            stable = sum(e.payload["usage"]["total_tokens"] for e in events[first + 1:]
                         if e.event_type == "request_settled")
    sent = {k: v["physical_requests"] for k, v in usage["by_node"].items()}
    return dict(first_edit_step=edits[0] if edits else None, no_edit=not edits, revision=revision,
                tokens_after_stable_pass=stable, repeat_checks=repeated, review_extra_checks=extra,
                proactive_checks=proactive, public_checks=state.public_runs, coverage_checks=state.coverage_runs,
                self_checks=self_checks, explore_triggered=any(sent.get(k) for k in _ASSISTANTS[:-1]),
                review_triggered=bool(sent.get("review")), explore_adopted=None, review_adopted=None,
                accepted_by_node=audit["accepted_by_node"], skipped=dict(skipped), attempts=audit["attempts"],
                observed=audit["observed"], rejected=audit["rejected"], conflicts=audit["conflicts"],
                current_references=audit["current_references"])


def audit_attempt(run: Path, plan: dict, job: dict, trial: TrialResult, checks: Checklist) -> tuple:
    directory = run / "traces"
    task = plan["tasks"][trial.task_id]
    runtime = expected_runtime(plan, job)
    config = config_for(trial.variant, plan["purpose"])
    reason = "terminal_mismatch"
    try:
        events = trace_events(directory, trial.run_id)
        state = _validate_attempt(events, task, runtime, trial, config)
        reason = "ledger_mismatch"
        usage, requests = account(events, config, plan["model_aliases"], trial.budget.model_dump(mode="json"))
        require(usage is not None, "缺少逐笔请求")
        reason = "coordination_mismatch"
        _check_nodes(events, directory, runtime, trial.run_id)
        audit = audit_trace(directory / (trial.run_id + ".jsonl"))
        require(audit["attempts"] == 1, "混入其他代次")
        reason = "online_evidence_mismatch"
        require(set(state.evidence) == ({r.id for r in checks.items} if runtime["closeout"]["coverage"] else set()),
                "实际逐项记录与分组不符")
        _check_online(events, task, checks, state, trial)
        reason = "process_mismatch"
        actions = process(events, audit, usage, state)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        raise TraceProblem(reason) from exc
    actions["public_checks"] = trial.closeout.public_runs
    return usage, requests, actions, state

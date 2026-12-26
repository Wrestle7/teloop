"""按冻结分配重算旧双测、正常交卷和同版净补丁的真实交付。"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess

from agent_harness.evals.runner import BenchmarkTask, TrialResult
from agent_harness.sandbox.candidate import CandidateDrift
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.sandbox.workspace import SandboxInitError
from scripts import frozen_replay as replay
from scripts.frozen_protocol import host, source_digest
from scripts.frozen_replay import replay_patch as replay_patch
from scripts.frozen_study import TrialEvidenceError, _save, config_for, load_batch, load_plan, read_trial
from scripts.frozen_trace import TraceProblem, account, audit_attempt
from scripts.study_report import require, trace_events


VERSION = "frozen-scores-v1"
_KEYS = ("task_id", "variant", "trial_index", "run_id", "stratum")
_EVIDENCE = ("trace_complete", "artifacts_bound", "replay_consistent", "checks_conclusive", "configuration_bound")
_ONLINE_FAILURES = {
    "pytest_environment", "pytest_timeout", "pytest_error", "permission_denied", "hidden_tests_denied",
    "hidden_tests_timeout", "hidden_tests_error", "hidden_tests_drift", "no_hidden_tests", "request_unknown",
    "test_tampered", "invalid_test_config", "candidate_drift", "trial_exception",
}
_COVERAGE_ERRORS = {
    "invalid_path", "missing_file", "not_collected", "collection_or_runtime_error", "timeout",
    "invalid_report", "nonzero_exit", "duplicate_instance", "unexpected_instance", "missing_instance",
    "observed_only", "skipped", "error", "permission_denied", "pytest_environment",
}
_REPLAY_ERRORS = {"environment_error", "candidate_drift", "invalid_patch", "timeout", "permission_denied"}


def missing_row(assignment: dict) -> dict:
    """未执行的分配保留分母。没有观测值就不对费用、耗时和操作次数填零。"""
    usage = dict.fromkeys(("known_tokens", "known_cost_usd", "total_tokens", "total_cost_usd",
                           "physical_requests", "unknown_requests", "reserved_cost_usd", "missing_usage_requests",
                           "prompt_tokens", "completion_tokens", "cached_prompt_tokens", "steps", "retries"))
    usage.update(by_node={}, complete=False, model_status="unknown", model_counts={})
    process = dict.fromkeys(("first_edit_step", "no_edit", "tokens_after_stable_pass", "repeat_checks",
                             "explore_triggered", "review_triggered", "explore_adopted", "review_adopted",
                             "review_extra_checks", "proactive_checks", "coverage_checks", "public_checks",
                             "self_checks", "accepted_by_node", "skipped"))
    return dict(**{k: assignment[k] for k in _KEYS}, state="missing", stop_reason=None, limit_reason=None,
                double_pass=False, normal_delivery=False, replay_delivery=False, usable_limit=False,
                wrong_delivery=False, uncertainty=["missing_trial"], usage=usage, latency_sec=None,
                process=process, evidence=dict.fromkeys(_EVIDENCE))


def _all(values) -> bool | None:
    known = set(values)
    return False if False in known else True if known == {True} else None


def integrity(rows: list[dict]) -> dict:
    ids = [uid for r in rows for uid in r["evidence"].get("request_ids", [])]
    checked = _all(r["evidence"]["trace_complete"] for r in rows)
    status = {r["usage"]["model_status"] for r in rows}
    return dict(assignments_complete=bool(rows) and all(r["state"] == "recorded" for r in rows),
                usage_complete=_all(r["usage"]["complete"] for r in rows),
                model_consistent=(False if status & {"alias", "mismatch"} else True if status == {"exact"} else None),
                unique_requests=False if len(ids) != len(set(ids)) else checked,
                **{key: _all(r["evidence"][key] for r in rows) for key in _EVIDENCE})


def assemble_scores(plan: dict, rows: list[dict]) -> dict:
    """由已校验的分配逐一生成报告。载入时还要以批次原件重新生成所有行。"""
    assignments = plan["assignments"]
    require(assignments and len(assignments) == len(rows) == len({r["run_id"] for r in rows})
            and len({(r["task_id"], r["variant"], r["trial_index"]) for r in rows}) == len(rows)
            and all({k: row[k] for k in _KEYS} == job for row, job in zip(rows, assignments)),
            "评分与分配不符或试次重复")
    data = dict(version=VERSION, plan=plan, rows=rows, integrity=integrity(rows))
    return dict(**data, digest=manifest_digest(data))


def at_limit(stop_reason: str | None, limit_reason: str | None) -> bool:
    """沿用旧终态分组，只接受实际耗尽额度或循环保护，排除输入超界等配置问题。"""
    return (stop_reason == "loop_detected" or
            stop_reason == "max_steps" and limit_reason in (None, "step_limit") or
            stop_reason == "max_cost" and limit_reason in ("cost_limit", "request_limit"))


def _unique(pairs: list[tuple]) -> dict:
    data = dict(pairs)
    require(len(data) == len(pairs), "评分凭据存在重复字段")
    return data


def _bytes(path: Path) -> bytes:
    require(path.absolute() == path.resolve() and path.is_file(), "评分凭据缺失或被重定向")
    return path.read_bytes()


def _json(path: Path) -> dict:
    value = json.loads(_bytes(path), object_pairs_hook=_unique)
    require(isinstance(value, dict), "评分凭据格式错误")
    return value


def _write(path: Path, data: dict) -> None:
    _save(path.parent, path.name, data)


def _receipt_hashes(run: Path, job: dict) -> dict:
    name = job["run_id"]
    hashes = {}
    for rel, key in (("attempts/" + name + ".json", "attempt_sha256"), ("receipts/" + name + ".json", "run_receipt_sha256"),
                     ("trials/" + name + ".json", "trial_sha256"), ("traces/" + name + ".jsonl", "trace_sha256")):
        path = run / rel
        if path.is_file():
            hashes[key] = replay.digest(_bytes(path))
    return hashes


def _interrupt(run: Path, plan: dict, job: dict, reason: str) -> dict:
    """保留中断时能独立核对的物理开销。没有完整终态时任何成功标志都为假。"""
    row = missing_row(job)
    row.update(state="interrupted", uncertainty=[reason])
    row["evidence"].update(_receipt_hashes(run, job), trace_complete=False)
    if reason == "evidence_mismatch":
        row["evidence"]["configuration_bound"] = False
        return row
    if "trace_sha256" not in row["evidence"]:
        return row
    try:
        events = trace_events(run / "traces", job["run_id"])
        usage, records = account(events, config_for(job["variant"], plan["purpose"]), plan["model_aliases"], None)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        row["uncertainty"].append("invalid_ledger")
        return row
    if usage is not None:
        row["usage"] = usage
        row["evidence"].update(requests=records, request_ids=[r["id"] for r in records])
    return row


def _binding(run: Path, plan: dict, trial: TrialResult, patch: Path | None, hashes: dict) -> dict:
    task = plan["tasks"][trial.task_id]
    artifact = replay.patch_identity(patch, task["baseline_digest"])
    require(trial.candidate_digest == artifact["candidate_digest"]
            and trial.changes_digest == artifact["changes_digest"], "补丁不对应停止版本")
    if patch is not None:
        uid = artifact["delivery_id"]
        require(isinstance(uid, str) and re.fullmatch("[0-9a-f]{64}", uid), "缺少交付标识")
        index = _json(run / "traces/deliveries/.index" / (uid + ".json"))
        require(index == dict(version=1, delivery_id=uid, candidate_digest=trial.candidate_digest,
                              patch_sha256=artifact["patch_sha256"], manifest_sha256=artifact["manifest_sha256"]),
                "交付索引未指向同一份净补丁")
    return dict(kind="frozen_trial", run_id=trial.run_id, task_id=trial.task_id,
                stop_reason=trial.stop_reason, protocol_digest=plan["protocol_digest"],
                **{k: task[k] for k in ("baseline_digest", "tests_digest", "environment_digest",
                                         "hidden_digest", "mapping_digest")}, **hashes, **artifact)


def _judge(run: Path, plan: dict, task: BenchmarkTask | None, patch: Path | None,
           binding: dict, checks: replay.Checklist, state) -> dict:
    folder = run / "judgments" / binding["run_id"]
    require(folder.resolve() == folder, "独立回执目录被重定向")
    failure = folder / "failure.json"
    if not folder.exists() and task is not None:
        folder.mkdir(parents=True, mode=0o700)
        try:
            return replay.judge(task, patch, folder, binding, checks, plan["tool_timeout_sec"], state=state)
        except (TimeoutError, subprocess.TimeoutExpired):
            reason = "timeout"
        except CandidateDrift:
            reason = "candidate_drift"
        except PermissionError:
            reason = "permission_denied"
        except (SandboxInitError, OSError, subprocess.CalledProcessError):
            reason = "environment_error"
        except ValueError:
            reason = "invalid_patch"
        _write(failure, dict(binding=binding, reason=reason))
    if failure.is_file():
        record = _json(failure)
        require(record["binding"] == binding and record["reason"] in _REPLAY_ERRORS
                and not (folder / "receipt.json").exists(), "回放失败凭据与分配不符")
        return dict(**binding, failure=record["reason"], receipt_sha256=replay.digest(_bytes(failure)))
    return replay.read_judgment(folder, binding, checks)


def _outcomes(row: dict, trial: TrialResult, proof: dict, *, experiment: bool) -> None:
    """公开、逐项、终审分别判定。独立断言失败与无法判定可以同时出现。"""
    evidence, uncertainty = row["evidence"], row["uncertainty"]
    if "failure" in proof:
        uncertainty.append(proof["failure"])
        evidence.update(artifacts_bound=False, checks_conclusive=False)
        return
    states = {v for scope in proof["checks"].values() for v in scope.values()}
    inconclusive = states - {"assertion", "passed"}
    uncertainty.extend(sorted(inconclusive))
    if proof["manual"]:
        uncertainty.append("manual")
    evidence.update(artifacts_bound=True, checks_conclusive=not (inconclusive or proof["manual"]))
    public = proof["public"] == proof["regression"] == "passed"
    same = (trial.public_passed is public and
            (trial.hidden_passed is None and not public or trial.hidden_passed is (proof["hidden"] == "passed")))
    for key, item in trial.closeout.evidence.items():
        if item.status in {"verified", "failed"}:
            same &= proof["requirements"][key] == item.status
        elif item.tests and (item.status == "unverified" or trial.public_passed):
            uncertainty.append("unverified_online")
            uncertainty.extend("online_" + check.reason for check in item.checks if check.reason in _COVERAGE_ERRORS)
    if inconclusive or trial.verifier_reason in _ONLINE_FAILURES:
        evidence["replay_consistent"] = None
    else:
        evidence["replay_consistent"] = same
        if not same:
            uncertainty.append("replay_mismatch")
    # 在线验收是实验变量。未启用覆盖的组也要通过同一批独立必验实例。
    qualified = (experiment and row["double_pass"] and proof["eligible"]
                 and evidence["replay_consistent"] is True and "unverified_online" not in uncertainty
                 and any(r["node"] == "main" and r["phases"][-1] == "settled" for r in evidence["requests"]))
    row.update(replay_delivery=qualified and row["normal_delivery"],
               usable_limit=qualified and at_limit(row["stop_reason"], row["limit_reason"]),
               wrong_delivery=experiment and trial.stop_reason == "completed" and "assertion" in states)
    if not proof["eligible"]:
        row["process"]["tokens_after_stable_pass"] = None


def _score(run: Path, plan: dict, job: dict, task: BenchmarkTask | None) -> dict:
    try:
        trial = read_trial(run, plan, job)
    except TrialEvidenceError as exc:
        return _interrupt(run, plan, job, exc.reason)
    if trial is None:
        return missing_row(job)
    require(math.isfinite(trial.latency_sec), "耗时无效")
    reason = trial.verifier_reason
    if not trial.trace_path or trial.stop_reason == "error" or trial.tampered_files:
        issue = reason if reason in _ONLINE_FAILURES else "trial_exception"
        row = _interrupt(run, plan, job, issue)
        row.update(state="recorded", latency_sec=trial.latency_sec,
                   stop_reason="error" if trial.stop_reason == "error" else None)
        return row
    checks = replay.checklist(trial.task_id)
    try:
        usage, records, process, state = audit_attempt(run, plan, job, trial, checks)
    except TraceProblem as exc:
        return _interrupt(run, plan, job, reason if reason in _ONLINE_FAILURES else str(exc))
    hashes = _receipt_hashes(run, job)
    row = missing_row(job)
    double = trial.public_passed is True and trial.hidden_passed is True and reason == "public_and_hidden_passed"
    row.update(state="recorded", stop_reason=trial.stop_reason, limit_reason=trial.limit_reason,
               double_pass=double, normal_delivery=double and trial.stop_reason == "completed",
               latency_sec=trial.latency_sec, usage=usage, process=process, uncertainty=[])
    evidence = row["evidence"]
    evidence.update(**hashes, trace_complete=True, configuration_bound=True, requests=records,
                    request_ids=[r["id"] for r in records], public_passed=trial.public_passed,
                    hidden_passed=trial.hidden_passed)
    if reason in _ONLINE_FAILURES:
        row["uncertainty"].append(reason)
    elif reason not in {"public_and_hidden_passed", "hidden_tests_failed", "pytest_failed"}:
        row["uncertainty"].append("unknown_verdict")
    if trial.public_passed and trial.hidden_passed is None:
        row["uncertainty"].append("missing_hidden")
    if not usage["complete"]:
        row["uncertainty"].append("usage_incomplete")
    if usage["model_status"] in {"mismatch", "unknown", "alias"}:
        row["uncertainty"].append("model_" + usage["model_status"])
    if trial.patch_error or (not trial.patch_path and trial.changes_digest != replay.EMPTY):
        row["uncertainty"].append("patch_export_error" if trial.patch_error else "missing_patch")
        evidence["artifacts_bound"] = False
        return row
    patch = run / trial.patch_path if trial.patch_path else None
    try:
        binding = _binding(run, plan, trial, patch, hashes)
    except (ValueError, OSError, TypeError, KeyError):
        evidence["artifacts_bound"] = False
        row["uncertainty"].append("invalid_manifest")
        return row
    proof = _judge(run, plan, task, patch, binding, checks, state)
    evidence["replay"] = proof
    _outcomes(row, trial, proof, experiment=plan["purpose"] == "experiment")
    row["uncertainty"] = sorted(set(row["uncertainty"]))
    return row


def _derive(run: Path, plan: dict, tasks: dict[str, BenchmarkTask]) -> dict:
    rows = [_score(run, plan, job, tasks.get(job["task_id"])) for job in plan["assignments"]]
    folder = run / "judgments"
    actual = set()
    if folder.exists():
        require(folder.resolve() == folder and all(p.resolve() == p and p.is_dir() for p in folder.iterdir()),
                "独立回执目录异常")
        actual = {p.name for p in folder.iterdir()}
    require(actual == {row["run_id"] for row in rows if "replay" in row["evidence"]},
            "存在无法追溯到当前分配的独立回放")
    return assemble_scores(plan, rows)


def load_scores(path: Path) -> dict:
    """只读复算。无需 Docker、上游源码缓存、工作区副本、模型凭据或原宿主绝对路径。"""
    path = path.absolute()
    require(path.name == "scores.json", "请指定批次内的 scores.json")
    reported = _json(path)
    run = path.parent
    plan = load_plan(run)
    require(reported.get("plan") == plan, "报告与冻结计划不一致")
    derived = _derive(run, plan, {})
    require(manifest_digest(derived) == manifest_digest(reported), "成绩与原始凭据的离线复算不一致")
    return derived


def score_batch(run: Path, suite: Path | None = None) -> dict:
    """从干净基线独立重验并保留原始报告。相同目录再次调用时只接受能重算的已封存结果。"""
    run = run.absolute()
    path = run / "scores.json"
    if suite is None:
        plan, tasks = load_plan(run), {}
        require(not (run / "execution.json").exists(), "已有试次的独立评分需要冻结套件")
    else:
        plan, tasks = load_batch(run, suite)
    if path.exists():
        return load_scores(path)
    if plan["purpose"] == "experiment":
        require(source_digest() == plan["source_digest"] and host() == plan["host"],
                "正式评分需要冻结的程序、宿主和依赖")
    data = _derive(run, plan, tasks)
    if suite is not None:
        require(load_batch(run, suite)[0] == plan, "评分期间计划或材料被改动")
    require(manifest_digest(_derive(run, plan, {})) == manifest_digest(data), "独立验收与回执复算不一致")
    if plan["purpose"] == "experiment":
        require(source_digest() == plan["source_digest"] and host() == plan["host"],
                "正式评分期间程序、宿主或依赖发生变化")
    _write(path, data)
    return load_scores(path)

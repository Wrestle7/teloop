"""不调用模型。用发布归档、真实预占、零发送试次和原件副本核对分母及追溯。"""
from __future__ import annotations

import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import shutil

import pytest

from agent_harness.runtime.budget import BudgetLedger
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.schemas import BudgetState
from agent_harness.trace import JsonlTraceWriter, read_trace
from scripts.frozen_protocol import archive, config_for, describe
from scripts.frozen_replay import checklist, digest, legacy_holdout, summarize_checks
from scripts.frozen_score import assemble_scores, load_scores, missing_row, score_batch
from scripts.frozen_study import create_batch, execute_batch, read_trial
from scripts.frozen_trace import _validate_guard, account
from scripts.real_suite import DATA, ROOT


def test_all_missing_allocations_are_denominators_not_trial_results():
    for mode, arm, count in (("diagnostic", None, 160), ("blind", "G", 216)):
        plan = describe(mode, arm)
        rows = [missing_row(job) for job in plan["assignments"]]
        result = assemble_scores(plan, rows)
        assert len(result["rows"]) == count and not result["integrity"]["assignments_complete"]
        assert all(v is not True for v in result["integrity"].values())
        assert all(r["state"] == "missing" and r["stop_reason"] is None and r["latency_sec"] is None
                   and r["usage"]["total_cost_usd"] is None and r["usage"]["total_tokens"] is None
                   and r["process"]["no_edit"] is None and not r["replay_delivery"]
                   and not r["normal_delivery"] and not r["double_pass"] and not r["usable_limit"]
                   and not r["wrong_delivery"] and r["uncertainty"] == ["missing_trial"] for r in rows)
        for damaged in (rows[:-1], rows[:-1] + rows[:1], rows[::-1]):
            with pytest.raises(ValueError, match="分配"):
                assemble_scores(plan, damaged)


def test_all_frozen_instances_recompute_and_holdout_labels_are_omitted():
    report = archive("blind")
    counts = Counter()
    for key, record in report["tasks"].items():
        contract = checklist(key)
        for label in ("original", "reference"):
            source = record[label]
            summary = summarize_checks(source["checks"], contract)
            assert summary["requirements"] == source["requirements"] and summary["regression"] == "passed"
            assert summary["public"] == summary["hidden"] == ("passed" if label == "reference" else "assertion")
            assert all(node not in json.dumps(summary) for node in contract.nodes["hidden"])
            counts[label] += sum(len(cases) for cases in summary["checks"].values())
    assert counts == {"original": 146, "reference": 146}
    record = next(iter(report["tasks"].values()))
    record["reference"]["checks"]["requirements"].popitem()
    with pytest.raises(ValueError, match="实例"):
        summarize_checks(record["reference"]["checks"], checklist(next(iter(report["tasks"]))))


def test_public_v2_has_one_manual_requirement_and_checkout_eol_is_not_a_runtime_digest():
    report = archive("diagnostic")
    manual = []
    for key in report["tasks"]:
        contract = checklist(key)
        manual.extend((key, r.id) for r in contract.items if not r.tests)
        source = (DATA / "checks" / key[-2:] / "test_hidden.py").read_bytes()
        lf = source.replace(b"\r\n", b"\n")
        windows = lf.replace(b"\n", b"\r\n")
        assert legacy_holdout(lf) == contract.hidden_digest == legacy_holdout(windows)
        assert manifest_digest({"test_hidden.py": digest(lf)}) != manifest_digest({"test_hidden.py": digest(windows)})
    assert manual == [("task_real_01", "space")]
    other = (DATA / "checks/04/test_hidden.py").read_bytes()
    assert legacy_holdout(other) != checklist("task_real_01").hidden_digest
    parent = report["tasks"]["task_real_04"]["original"]
    assert parent["hidden"] and not parent["public"]


@pytest.mark.asyncio
async def test_real_before_send_reservation_is_released_once_and_keeps_its_node(tmp_path):
    cfg = config_for("G", "experiment")
    state = BudgetState()
    trace = JsonlTraceWriter(tmp_path, tmp_path.name)
    ledger = BudgetLedger(cfg, state, trace=trace)
    prompt = json.loads((ROOT / "benchmarks/task_01_rate_limiter/task.json").read_bytes())["prompt"]
    for node in ("explore_a", "explore_b"):
        record = await ledger.reserve(node, 1, [{"role": "user", "content": prompt}], [])
        await ledger.abandon(record.request_id)
    events = read_trace(trace.path)
    usage, records = account(events, cfg, [], state.model_dump(mode="json"))
    assert usage["complete"] and usage["physical_requests"] == usage["total_tokens"] == usage["total_cost_usd"] == 0
    assert usage["model_status"] == "no_requests" and len(records) == 2
    assert {r["node"] for r in records} == set(usage["by_node"]) == {"explore_a", "explore_b"}
    assert all(r["phases"] == ["reserved", "released"] and r["reserve_usd"] > 0 for r in records)
    with pytest.raises(ValueError, match="重复"):
        account([*events, events[-1]], cfg, [], state.model_dump(mode="json"))
    with pytest.raises(ValueError, match="未核对"):
        account(events[:-1], cfg, [], state.model_dump(mode="json"))


def test_docker_real_zero_send_uses_all_slots_and_recomputes_after_relocation(tmp_path):
    if not os.environ.get("TELOOP_BLIND_SUITE"):
        pytest.skip("需用 TELOOP_BLIND_SUITE 指向完整的盲测装配目录")
    suite, run = Path(os.environ["TELOOP_BLIND_SUITE"]).absolute(), tmp_path / "original"
    plan = create_batch(run, suite, mode="blind", purpose="smoke", candidate="G")
    asyncio.run(execute_batch(run, suite, first=2))
    scores = score_batch(run, suite)
    assert len(scores["rows"]) == len(plan["assignments"]) == 216
    assert Counter(r["state"] for r in scores["rows"]) == {"recorded": 2, "missing": 214}
    first, second = scores["rows"][:2]
    assert (first["variant"], second["variant"]) == ("G", "current")
    assert first["process"]["skipped"] == {"explore_a": 1, "explore_b": 1, "join": 1, "review": 1}
    # 同一份零发送凭据能证明预演到限，无法证明正式预算也已耗尽。
    trial = read_trial(run, plan, plan["assignments"][0])
    events = read_trace(run / trial.trace_path)
    terminal = trial.budget, trial.stop_reason, trial.limit_reason
    _validate_guard(events, config_for("G", "smoke"), *terminal)
    with pytest.raises(ValueError, match="预占"):
        _validate_guard(events, config_for("G", "experiment"), *terminal)
    with pytest.raises(ValueError, match="保护记录"):
        _validate_guard([e for e in events if e.event_type != "guardrail_triggered"],
                        config_for("G", "smoke"), *terminal)
    for row in (first, second):
        assert row["stop_reason"] == "max_cost" and row["limit_reason"] == "cost_limit"
        assert row["process"]["no_edit"] and row["process"]["tokens_after_stable_pass"] is None
        assert row["usage"]["complete"] and not row["uncertainty"]
        assert row["usage"]["physical_requests"] == row["usage"]["known_cost_usd"] == 0
        assert not row["usable_limit"] and not row["replay_delivery"] and not row["wrong_delivery"]
        evidence = row["evidence"]
        assert evidence["checks_conclusive"] and evidence["replay_consistent"]
        proof = evidence["replay"]
        assert not proof["nonempty"] and not proof["eligible"] and proof["public"] == "assertion"
        assert proof["regression"] == "passed" and proof["hidden"] == "assertion"
        assert not proof["manual"]
    raw = (run / "scores.json").read_text(encoding="utf8")
    assert not any(value in raw for value in ("hidden_tests/", "test_hidden.py", str(run), "final_answer_preview"))
    copy = shutil.copytree(run, tmp_path / "copy")
    assert load_scores(copy / "scores.json") == scores
    # 即便两个组都是同一原版、同一题，整份回执也只归本次分配。
    assert first["evidence"]["replay"]["candidate_digest"] == second["evidence"]["replay"]["candidate_digest"]
    shutil.copyfile(copy / "judgments" / first["run_id"] / "hidden.xml",
                    copy / "judgments" / second["run_id"] / "hidden.xml")
    with pytest.raises(ValueError, match="原件"):
        load_scores(copy / "scores.json")
    missing = shutil.copytree(run, tmp_path / "missing")
    (missing / "trials" / (first["run_id"] + ".json")).unlink()
    with pytest.raises(ValueError, match="回放|复算"):
        load_scores(missing / "scores.json")
    cut = shutil.copytree(run, tmp_path / "cut")
    path = cut / "scores.json"
    scores["rows"].pop()
    scores["digest"] = manifest_digest({k: v for k, v in scores.items() if k != "digest"})
    path.write_text(json.dumps(scores), encoding="utf8")
    with pytest.raises(ValueError, match="复算"):
        load_scores(path)

"""真实冻结记录与分配。指定两套已装配目录后再走实际运行器和 Docker。"""
from __future__ import annotations

from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
from random import Random
import shutil
import subprocess
import sys

import pytest

from agent_harness.runtime.budget import BudgetExceeded, BudgetLedger
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.schemas import BudgetState
from scripts import blind_suite, frozen_study
from scripts.closeout_suite import hash_tree
from scripts.frozen_protocol import ARMS, archive, checked_tree, config_for, describe, validate_plan
from scripts.frozen_study import TrialEvidenceError, create_batch, execute_batch, load_batch, load_plan, read_trial
from scripts.real_suite import ROOT
from scripts.study import schedule


def test_legacy_and_frozen_cli_help_remain_separate():
    cmd = [sys.executable, "-m", "scripts.study"]
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1")
    old, new = [subprocess.check_output([*cmd, *extra, "--help"], cwd=ROOT, env=env, encoding="utf8", timeout=60)
                for extra in ([], ["frozen"])]
    assert "navigation" in old and "--max-estimate" in old
    assert all(action in new for action in ("preflight", "smoke", "experiment", "execute"))


def test_full_diagnostic_has_one_compatibility_pass_and_separate_treatments():
    plan = describe("diagnostic")
    jobs = plan["assignments"]
    assert len(jobs) == len({j["run_id"] for j in jobs}) == 160
    assert {j["variant"] for j in jobs[:20]} == {"current"}
    assert Counter(j["stratum"] for j in jobs[:20]) == {"single": 15, "cross": 5}
    for i in range(20, 160, 7):
        block = jobs[i:i + 7]
        assert len({j["task_id"] for j in block}) == 1 and {j["variant"] for j in block} == set(ARMS)
    assert plan["budget_usd"] == 56 and plan["request_ceiling"] == 4000
    for arm, cfg in plan["configs"].items():
        assert cfg["retrieval"] == ("off" if arm == "current" else "graph")
        assert cfg["closeout"]["coverage"] is (arm not in {"current", "A"})
        assert cfg["closeout"]["hint"] is (arm not in {"current", "A", "B"})
        assert cfg["explore"] == cfg["explore_evidence"] == (arm == "D")
        assert cfg.get("explore_team", False) is (arm in {"E", "G"})
        assert cfg.get("review_diff", False) is (arm in {"F", "G"})
        assert not any(cfg[k] for k in ("use_mcp", "skills", "match_skills", "enable_memory", "enable_lessons"))
        assert cfg["max_steps"] == cfg["request_limit"] == 25
        assert cfg["temperature"] == 0 and cfg["docker_image"] == blind_suite.IMAGE
        assert cfg["max_output_tokens"] == cfg["assistant_max_output_tokens"] == 1024


def _order_metrics(triples, arms):
    order, position = defaultdict(list), defaultdict(list)
    for i, (key, arm, repeat) in enumerate(triples):
        order[key, repeat].append(arm)
        position[key, repeat].append(i)
    pairs = Counter((a, b) for group in order.values() for a, b in zip(group, group[1:]))
    counts = [pairs[a, b] for a in arms for b in arms if a != b]
    span = [max(row) - min(row) for row in position.values()]
    coverage = sum(len({row.index(arm) for (key, _), row in order.items() if key == task}) == len(arms)
                   for task in {k for k, _ in order} for arm in arms)
    return round(sum(span) / len(span), 2), max(span), min(counts), max(counts), coverage


def test_same_assignments_compare_shuffle_legacy_schedule_and_balanced_rotation():
    plan = describe("blind", "G")
    arms = plan["arms"]
    assert arms == ["G", "current", "C"] and plan["control"] == "C"
    assert plan["budget_usd"] == 75.6 and plan["request_ceiling"] == 5400
    jobs = [(j["task_id"], j["variant"], j["trial_index"]) for j in plan["assignments"]]
    legacy = list(schedule(blind_suite.TASKS, arms, plan["repeats"], plan["seed"]))
    shuffled = legacy.copy()
    Random(plan["seed"]).shuffle(shuffled)
    assert set(jobs) == set(legacy) == set(shuffled) and len(set(jobs)) == len(jobs) == 216
    assert _order_metrics(shuffled, arms) == (107.26, 210, 15, 32, 16)
    assert _order_metrics(legacy, arms) == (2, 2, 0, 48, 21)
    assert _order_metrics(jobs, arms) == (2, 2, 24, 24, 72)
    for layer in ("single", "cross"):
        entries = [row for row, meta in zip(jobs, plan["assignments"]) if meta["stratum"] == layer]
        assert _order_metrics(entries, arms) == (2, 2, 12, 12, 36)


def test_control_deduplication_and_candidate_required_before_scheduling():
    plan = describe("blind", "C")
    assert plan["arms"] == ["C", "current"] and plan["control"] is None
    assert len(plan["assignments"]) == 144 and plan["budget_usd"] == 50.4
    with pytest.raises(ValueError, match="必须|预先"):
        describe("blind")
    with pytest.raises(ValueError, match="诊断"):
        describe("diagnostic", "C")


def test_admission_uses_the_same_actual_estimate_and_zero_send_guard():
    for arm in ("current", *ARMS):
        cfg = config_for(arm, "experiment")
        smoke = config_for(arm, "smoke")
        assert not cfg.has_api_key and not smoke.has_api_key
        assert cfg.base_url == smoke.base_url == "https://api.deepseek.com" and cfg.model == "deepseek-flash"
        assert cfg.model_dump(exclude={"max_cost_usd"}) == smoke.model_dump(exclude={"max_cost_usd"})
        assert cfg.estimate_cost_usd(cfg.input_bound, cfg.max_output_tokens) == .0208896
        BudgetLedger(cfg, BudgetState()).team_admission()
        with pytest.raises(BudgetExceeded, match="cost_limit"):
            BudgetLedger(smoke, BudgetState()).team_admission()


def test_concurrent_archive_publication_never_overwrites_the_first_copy(tmp_path):
    report = archive("blind")

    def write():
        try:
            frozen_study._save(tmp_path, "verification.json", report)
            return True
        except FileExistsError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: write(), range(2))) == [False, True]
    path, = tmp_path.iterdir()
    assert json.loads(path.read_bytes()) == report


def test_an_empty_directory_can_leak_the_identity_of_another_task(tmp_path):
    material = tmp_path / blind_suite.TASKS[0]
    shutil.copytree(blind_suite.CASES / "01", material)
    before = checked_tree(material)
    (material / blind_suite.TASKS[1]).mkdir()
    assert before == checked_tree(blind_suite.CASES / "01")
    with pytest.raises(ValueError, match="未登记的目录"):
        checked_tree(material)


def _suite(mode: str) -> Path:
    name = f"TELOOP_{mode.upper()}_SUITE"
    if not os.environ.get(name):
        pytest.skip(f"完整的上游工作树不随发行包分发，指定 {name} 后进行实测")
    return Path(os.environ[name]).absolute()


@pytest.mark.parametrize(("mode", "candidate", "count"), [("diagnostic", None, 160), ("blind", "G", 216)])
@pytest.mark.asyncio
async def test_materialized_preflight_and_tampering(tmp_path, mode, candidate, count):
    suite, run = _suite(mode), tmp_path / "batch"
    plan = create_batch(run, suite, mode=mode, candidate=candidate)
    stored, tasks = load_batch(run, suite)
    assert stored == plan and len(plan["assignments"]) == count
    assert set(plan["tasks"]) == set(tasks)
    assert all(len(item["bindings"]) == len(plan["arms"]) for item in plan["tasks"].values())
    assert all(read_trial(run, plan, job) is None for job in plan["assignments"])
    with pytest.raises(ValueError, match="预检不能启动"):
        await execute_batch(run, suite)
    assert {p.name for p in run.iterdir()} == {"plan.json"}
    changed = deepcopy(plan)
    changed["assignments"][0] = changed["assignments"][1]
    del changed["protocol_digest"]
    changed["protocol_digest"] = manifest_digest(changed)
    with pytest.raises(ValueError, match="分配"):
        validate_plan(changed)

    # 将另一真实题的隐藏检查与同步更新的本地 SHA 一起换入副本。
    copy = tmp_path / "material"
    shutil.copytree(suite / "suite", copy / "suite")
    for name in (*tasks, "suite"):
        shutil.copyfile(suite / (name + ".json"), copy / (name + ".json"))
    first, second = list(tasks)[:2]
    hidden = "hidden_tests/test_hidden.py"
    shutil.copyfile(copy / "suite" / second / hidden, copy / "suite" / first / hidden)
    if mode == "diagnostic":
        meta = json.loads((copy / "suite.json").read_bytes())
        meta["sha256"] = hash_tree(copy / "suite")
        (copy / "suite.json").write_text(json.dumps(meta), encoding="utf8")
    with pytest.raises(ValueError, match="字节"):
        load_batch(run, copy)


@pytest.mark.asyncio
async def test_real_formal_plan_requires_budget_and_digest_before_any_launch(tmp_path):
    run, suite = tmp_path / "experiment", _suite("blind")
    plan = create_batch(run, suite, mode="blind", purpose="experiment", candidate="G")
    with pytest.raises(ValueError, match="预算"):
        await execute_batch(run, suite, confirm=plan["protocol_digest"])
    with pytest.raises(ValueError, match="摘要"):
        await execute_batch(run, suite, confirm=plan["suite_digest"], budget_usd=plan["budget_usd"])
    assert {p.name for p in run.iterdir()} == {"plan.json"}


@pytest.mark.asyncio
async def test_docker_smoke_real_first_block_relocates_and_refuses_relaunch(tmp_path):
    run, suite = tmp_path / "smoke", _suite("blind")
    plan = create_batch(run, suite, mode="blind", purpose="smoke", candidate="G")
    await execute_batch(run, suite, first=3)
    changed = deepcopy(plan)
    changed["purpose"] = "experiment"
    del changed["protocol_digest"]
    changed["protocol_digest"] = manifest_digest(changed)
    with pytest.raises(ValueError, match="预算"):
        validate_plan(changed)
    copy = tmp_path / "migrated"
    shutil.copytree(run, copy)
    assert load_plan(copy) == plan
    for job in plan["assignments"][:3]:
        trial = read_trial(copy, plan, job)
        assert trial.stop_reason == "max_cost" and trial.limit_reason == "cost_limit"
        assert trial.budget.physical_requests == trial.total_tokens == trial.cost_usd == 0
        assert trial.verifier_reason == "pytest_failed" and not trial.patch_path
    assert read_trial(copy, plan, plan["assignments"][3]) is None
    with pytest.raises(ValueError, match="禁止重复"):
        await execute_batch(run, suite, first=3)
    first, second = plan["assignments"][:2]
    target = copy / "traces" / (first["run_id"] + ".jsonl")
    shutil.copyfile(copy / "traces" / (second["run_id"] + ".jsonl"), target)
    with pytest.raises(TrialEvidenceError, match="evidence_mismatch"):
        read_trial(copy, plan, first)
    target.unlink()
    with pytest.raises(TrialEvidenceError, match="missing_trace"):
        read_trial(copy, plan, first)

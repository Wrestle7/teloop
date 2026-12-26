"""只用原始发布记录和真实冻结分配。未执行的分配保留缺失状态。"""
from itertools import product
import json
from math import ceil

import pytest

from scripts.frozen_metrics import tables
from scripts.frozen_protocol import describe
from scripts.frozen_report import _release, _review
from scripts.frozen_score import assemble_scores, missing_row
from scripts.frozen_statistics import HISTORY, comparisons, history, paired_effect


@pytest.fixture(scope="module")
def archived():
    return history()


def test_same_population_and_distinct_sampling_units(archived):
    assert archived["verified"] == 450
    assert sum(archived["excluded_small"].values()) == 166
    assert len(archived["studies"]) == 9
    assert sum(item["n"] for item in archived["studies"].values()) == archived["included"] == 284
    progress = archived["studies"]["progress"]
    holdout = archived["studies"]["holdout"]
    assert progress["code_sha256"] != holdout["code_sha256"]
    normal = progress["comparisons"]["on-off"]["completed"]
    assert (normal["pairs"], normal["tasks"], normal["repeats"], normal["numerator"]) == (48, 16, 3, 8)
    assert normal["strata"] == {"single": 11, "cross": 5}
    assert normal["ci95"] == [3 / 48, 13 / 48]
    assert normal["exact_trial_ci95"] == [2 / 48, 14 / 48]
    assert normal["mc_task_ci95"] == [4 / 48, 13 / 48]
    assert "mcnemar" not in normal
    assert "replay_delivery" not in progress["comparisons"]["on-off"]


def test_enumerate_every_draw_of_four_real_holdout_tasks(archived):
    """用 4⁴ 个有序样本直接枚举，独立复核整数卷积。"""
    trials = json.loads((HISTORY / "trials.json").read_bytes())
    batch = [r for r in trials if r["study"] == "holdout"]
    tasks = sorted({r["task"] for r in batch})
    assert len(tasks) == 4
    for metric, effect in archived["studies"]["holdout"]["comparisons"]["on-off"].items():
        assert effect["strata"] == {"single": 4}
        sums = [sum(r[metric] * (1 if r["variant"] == "on" else -1) for r in batch if r["task"] == task)
                for task in tasks]
        draws = sorted(map(sum, product(sums, repeat=len(tasks))))
        assert effect["ci95_numerator"] == [draws[ceil(len(draws) * p) - 1] for p in (.025, .975)]


def test_single_pairs_exact_mcnemar_and_no_discordant_case(archived):
    retention = archived["studies"]["retention"]["comparisons"]
    retained = retention["retained-off"]
    assert retained["passed"]["ci95"] == [-3 / 20, 5 / 20]
    assert retained["completed"]["ci95"] == [-5 / 20, 3 / 20]
    assert retained["passed"]["mcnemar"] == {"discordant": 5, "p_two_sided": 1}
    assert retention["compact-off"]["completed"]["mcnemar"] == {"discordant": 10, "p_two_sided": 22 / 1024}
    retrieval = archived["studies"]["retrieval"]["comparisons"]
    assert retrieval["map-off"]["passed"]["mcnemar"] == {"discordant": 0, "p_two_sided": 1}


def test_repeat_alignment_rejects_deleted_or_duplicate_archived_observation(archived):
    strata = {row["id"]: "single" if len(row["changed"]) == 1 else "cross"
              for row in json.loads((HISTORY / "validation.json").read_bytes())}
    batch = [dict(task_id=r["task"], stratum=strata[r["task"]], trial_index=r["repeat"],
                  variant=r["variant"], passed=r["passed"])
             for r in json.loads((HISTORY / "trials.json").read_bytes()) if r["study"] == "progress"]
    contrast = {"on": 1, "off": -1}
    expected = archived["studies"]["progress"]["comparisons"]["on-off"]["passed"]
    assert paired_effect(batch[::-1], contrast, "passed", 3, compare_methods=True) == expected
    with pytest.raises(ValueError, match="配对"):
        paired_effect(batch[:-1], contrast, "passed", 3)
    with pytest.raises(ValueError, match="重复"):
        paired_effect(batch + batch[-1:], contrast, "passed", 3)


@pytest.fixture(scope="module")
def unstarted():
    result = {}
    for mode, candidate in (("diagnostic", None), ("blind", "G"), ("blind", "C")):
        declaration = describe(mode, candidate)
        missing = [missing_row(job) for job in declaration["assignments"]]
        result[candidate] = assemble_scores(declaration, missing)
    return result


def test_preflight_missing_assignments_remain_in_every_denominator(unstarted):
    scores = unstarted["G"]
    plan, rows = scores["plan"], scores["rows"]
    summaries = tables(plan, rows)
    assert len(rows) == 216
    assert len(summaries["by_task"]) == 24
    for arm in ("G", "current", "C"):
        group = summaries["by_arm"][arm]
        assert group["n"] == 72 and group["states"] == {"missing": 72}
        assert group["uncertainty"] == {"missing_trial": 72}
        assert group["submitted"] == 0 and group["wrong_per_submitted"] is None
        assert group["usage"]["total_tokens"] is None and group["usage"]["total_cost_usd"] is None
        assert group["usage"]["tokens_per_delivery"] is None
        assert group["usage"]["cost_per_delivery_usd"] is None
        assert group["process"]["no_edit"]["rate"] is None
        assert group["process"]["explore_adopted"] == {"observed": 0, "known_sum": None}
        assert group["latency_sec"] == {"observed": 0, "p50": None, "p95": None}
        assert all(info[arm]["n"] == 36 for info in summaries["by_stratum"].values())
        for task, arms in summaries["by_task"].items():
            trials = [r for r in rows if r["task_id"] == task and r["variant"] == arm]
            assert arms[arm]["run_ids"] == [r["run_id"] for r in sorted(trials, key=lambda r: r["trial_index"])]
    with pytest.raises(ValueError, match="分配"):
        tables(plan, [row for row in rows if row["task_id"] != rows[0]["task_id"]])


def test_no_trial_can_be_promoted_by_preflight_or_missing_control(unstarted):
    scores = unstarted["G"]
    plan, rows = scores["plan"], scores["rows"]
    groups = tables(plan, rows)["by_arm"]
    effects = comparisons(plan, rows)
    assert set(effects) == {"G-current", "G-C"}
    assert all(e["replay_delivery"]["pairs"] == 72 for e in effects.values())
    review = _review(None, scores["digest"])
    decision = _release(plan, scores["integrity"], review, groups, effects)
    assert not decision["recommend_default"] and not decision["recommend_collaboration"]
    assert not decision["checks"]["blind_experiment"] and not decision["checks"]["actual_model"]
    assert not decision["checks"]["automatic"] and not decision["checks"]["independent_review"]
    assert not any(decision["engineering"].values())
    for key in ("primary", "collaboration"):
        assert not decision[key]["checks"]["positive_lower_bound"]
        assert decision[key]["checks"]["tokens_per_delivery_not_higher"] is None
    del effects["G-C"]
    incomplete = _release(plan, scores["integrity"], review, groups, effects)
    assert not incomplete["collaboration"]["available"] and not incomplete["recommend_default"]
    alone = unstarted["C"]
    assert set(comparisons(alone["plan"], alone["rows"])) == {"C-current"}


def test_diagnostic_pair_set_and_interaction_are_distinct(unstarted):
    scores = unstarted[None]
    assert len(scores["rows"]) == 160
    effects = comparisons(scores["plan"], scores["rows"])
    assert set(effects) == {"A-current", "B-A", "C-B", "D-C", "E-D", "E-C", "F-C",
                            "G-E", "G-F", "G-C", "G-E-F+C"}
    assert effects["G-E-F+C"]["replay_delivery"]["pairs"] == 20
    assert "mcnemar" not in effects["G-E-F+C"]["replay_delivery"]
    assert effects["B-A"]["replay_delivery"]["mcnemar"]["discordant"] == 0


def test_empty_manual_review_is_unknown_and_bound_to_its_own_batch(unstarted, tmp_path):
    first, second = unstarted["C"], unstarted["G"]
    path = tmp_path / "review.json"
    path.write_text(json.dumps({"scores_digest": first["digest"]}), encoding="utf8")
    evidence = _review(path, first["digest"])
    assert all(v is None for section in evidence.values() for v in section.values())
    with pytest.raises(ValueError, match="本次评分"):
        _review(path, second["digest"])

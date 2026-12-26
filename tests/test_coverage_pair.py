"""只用本次真实归档和上游清单，不付款，也不依赖未公开的轨迹或缓存。"""
import ast
from hashlib import sha256
import json
from pathlib import Path

import pytest

from agent_harness.closeout import CloseoutConfig
from agent_harness.sandbox.patch import export_patch, inspect_patch
from agent_harness.tools.development import create_exclusive
from scripts.coverage_analysis import verify_export
from scripts.coverage_gap import archive_digest, diagnostic_hashes
from scripts.coverage_pair import CNY_CAP, TASKS, TOKEN_CAP

DATA = Path(__file__).resolve().parents[1] / "benchmarks_real"
RESULTS = DATA / "results/20261215-coverage"


def read(name):
    return json.loads((RESULTS / (name + ".json")).read_text(encoding="utf8"))


@pytest.mark.parametrize("archive", ["results", "history", "qwen"])
def test_pair_archive(archive):
    data = read(archive)
    verify_export(data)
    design = data["design"]
    assert design["arms"]["early"] == {**design["arms"]["B"], "early_coverage": True}
    assert design["arms"]["B"]["coverage"] and not design["arms"]["B"]["early_coverage"]
    assert set(design["tasks"]).isdisjoint(TASKS) == (archive == "history")
    if archive == "qwen":
        assert [pair["task_id"][-2:] for pair in data["metrics"]["pairs"]] == ["02", "03", "12"]
        assert data["cost"]["requests"] == 54 and data["cost"]["tokens"] == 250870
        assert all(group["trials"] == 3 and group["passed"] == group["delivered"] == 0
                   for group in data["metrics"]["groups"].values())
    manifest = {m["id"]: m for m in json.loads((DATA / "manifest.json").read_text(encoding="utf8"))}
    for name, task in data["suite"]["tasks"].items():
        assert task["fix"] == manifest[name]["commit"]
        folder = DATA / "closeout" / name[-2:]
        mapping = json.loads((folder / "requirements.json").read_text(encoding="utf8"))
        items = CloseoutConfig(coverage=True, requirements=mapping).requirements
        assert {i.id for i in items} == task["reference"]["requirements"].keys()
        module = ast.parse((folder / "test_requirements.py").read_text(encoding="utf8"))
        functions = {f.name for f in module.body if isinstance(f, ast.FunctionDef)}
        for item in items:
            for node in item.tests:
                path, case = node.split("::")
                assert path == "requirements_public/test_requirements.py" and case in functions


def test_first_edit_eligibility_and_paired_outcomes():
    data = read("results")
    pairs = data["metrics"]["pairs"]
    exposed = [p for p in pairs if p["feedback"] == "earlier_feedback"]
    assert [p["task_id"][-2:] for p in exposed] == ["02", "03", "12"]
    assert len(pairs) == 10
    for p in pairs:
        if p["first_edit"] is None:
            assert p["feedback"] == "no_edit" and p["same_final"] and p["delta_tokens"] == 0
            assert not p["B"]["passed"] and not p["early"]["passed"]
        else:
            assert p["shared_steps"] == p["first_edit"]
    effects = data["metrics"]["effects"]
    assert effects["passed"] == dict(early_only=0, B_only=1, both=2, neither=7, delta_pp=-10, exact_p=1)
    assert effects["delivered"] == dict(early_only=1, B_only=1, both=1, neither=7, delta_pp=0, exact_p=1)


def test_combined_budget_and_cache_accounting():
    main, history = read("results"), read("history")
    costs = [d["cost"] for d in (main, history)]
    assert sum(c["tokens"] for c in costs) == 878527 <= TOKEN_CAP
    assert sum(c["cny"] for c in costs) <= CNY_CAP
    assert sum(c["requests"] for c in costs) == 175
    assert history["metrics"]["groups"]["B"]["new_tokens"] == 0
    for d in (main, history):
        assert sum(r["trial"]["total_tokens"] for r in d["entries"]) == (
            sum(v["total_tokens"] for v in d["usage"].values()) + d["metrics"]["shared_tokens"])
        assert not any(t in json.dumps(d) for t in ("trace_path", "patch_path", "arguments_raw", "api_key"))


def test_independent_regression_uses_exact_final_files():
    cases = read("upstream")["cases"]
    tested = set()
    for name, expected in [("results", {"B": (2, 1), "early": (2, 2)}),
                           ("history", {"B": (1, 1), "early": (2, 0)})]:
        data = read(name)
        counts = {arm: [] for arm in expected}
        for entry in data["entries"]:
            trial = entry["trial"]
            task, arm = trial["task_id"], trial["variant"]
            if not entry["has_patch"]:
                assert not trial["passed"]
                continue
            tested.add(task)
            case = cases[task]
            assert case["base"] == data["suite"]["tasks"][task]["base"]
            assert case["original"]["exit"] == case["reference"]["exit"] == 0
            assert entry["versions"][-1]["version_key"] == case[arm]["version_key"]
            if trial["passed"] and case[arm]["exit"] == 0:
                assert case[arm]["passed"] == case["original"]["passed"]
                assert case[arm]["skipped"] == case["original"]["skipped"]
                counts[arm].append(trial["stop_reason"] == "completed")
        assert {arm: (len(v), sum(v)) for arm, v in counts.items()} == expected
    assert tested == cases.keys()
    assert cases["task_real_11"]["B"]["passed"] is None and cases["task_real_11"]["B"]["syntax_error"]


def test_same_first_edit_has_a_missed_upstream_regression():
    gap, data = read("gap"), read("results")
    upstream = read("upstream")["cases"][gap["task_id"]]
    assert upstream["B"]["failed_cases"] == ["test_slicing_reset"]
    assert gap["adapter_sha256"] == archive_digest(DATA / "closeout/03/upstream_adapter.py")
    early = next(r for r in data["entries"] if r["trial"]["task_id"] == gap["task_id"]
                 and r["trial"]["variant"] == "early")
    for mode in ("original", "extended"):
        points = gap[mode]
        assert [p["version_key"] for p in points] == [v["version_key"] for v in early["versions"]]
        assert points[0]["checks_before_submit"] == points[0]["checks_after_submit"] == 1
        assert points[1]["checks_after_submit"] == 2 and points[1]["accepted"]
    assert gap["original"][0]["accepted"] and gap["extended"][0]["public"]
    assert gap["extended"][0]["reason"] == "requirement_failed"
    assert gap["extended"][0]["status"] == dict(bounded="verified", slice="failed", next_item="verified")


def test_iterator_regression_is_separate_from_original_scores():
    probe, main = read("iterator"), read("results")
    assert probe["probe_sha256"] == archive_digest(DATA / "closeout/02/iterator_probe.py")
    cases = probe["cases"]
    control = cases["reference"]["list"]
    assert cases["reference"]["iterator"] == cases["original"]["iterator"] == control
    assert cases["B"]["iterator"] == control[1:] and cases["B"]["list"] == control
    assert cases["B"]["status"]["normal"] == "failed"
    assert cases["early"]["iterator"] == control and cases["early"]["status"]["empty"] == "failed"
    for entry in main["entries"]:
        t = entry["trial"]
        if t["task_id"] == probe["task_id"]:
            assert entry["versions"][-1]["version_key"] == cases[t["variant"]]["version_key"]
            assert t["passed"] == (t["variant"] == "B")


@pytest.mark.parametrize("script, archive, key", [
    ("02/iterator_probe.py", "iterator", "probe_sha256"),
    ("03/upstream_adapter.py", "gap", "adapter_sha256"),
])
def test_diagnostic_text_and_patch_use_distinct_hash_contracts(tmp_path, script, archive, key):
    source = DATA / "closeout" / script
    expected = read(archive)[key]
    lf = source.read_bytes().replace(b"\r\n", b"\n")
    crlf = lf.replace(b"\n", b"\r\n")
    mixed = lf.replace(b"\n", b"\r\n", 1)
    other = source.with_name("test_requirements.py").read_bytes()
    assert len({lf, crlf, mixed, other}) == 4

    for name, content in (("LF", lf), ("CRLF", crlf), ("混合", mixed)):
        target = tmp_path / name / "归档 诊断.txt"
        create_exclusive(target, content)
        with pytest.raises(FileExistsError):
            create_exclusive(target, other)
        hashes = diagnostic_hashes(target)
        assert hashes.raw_sha256 == sha256(content).hexdigest()
        assert hashes.lf_sha256 == expected

    assert diagnostic_hashes(source.with_name("test_requirements.py")).lf_sha256 != expected

    patch = export_patch({"归档 诊断.txt": (lf, other)}, tmp_path / "诊断 变更.patch")
    assert inspect_patch(tmp_path / "LF", patch) == ["归档 诊断.txt"]
    for name, content in (("CRLF", crlf), ("混合", mixed)):
        with pytest.raises(ValueError, match="基线"):
            inspect_patch(tmp_path / name, patch, write=True)
        assert (tmp_path / name / "归档 诊断.txt").read_bytes() == content

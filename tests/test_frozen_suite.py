"""仅校验公开上游证据。完整红绿重跑由 scripts.frozen_suite 使用断网 Docker 执行。"""
from hashlib import sha256
import json
import shutil

import pytest

from scripts.closeout_suite import FROZEN, PUBLIC, TASKS, hash_tree, legacy_mapping, verify_tree
from scripts.coverage_pair import TASKS as PAIRED_TASKS
from scripts.frozen_suite import verify_report
from scripts.real_suite import DATA, STRESS_EXCLUSION


@pytest.mark.parametrize("change", ["case", "rename", "missing", "newline"])
def test_suite_hash_accepts_both_historical_orders_but_no_file_drift(tmp_path, change):
    # 同名目录前缀使逐层排序与对整个字符串排序不同，大小写使两个平台的旧顺序不同。
    readme, guide, case = "README.md", "blind/v1/README.md", "blind/v1/cases/01/case.json"
    for name in (readme, guide, case):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DATA / name, tmp_path / name)
    sibling = "blind.md"
    shutil.copyfile(DATA / guide, tmp_path / sibling)

    def digest(names):
        return sha256(b"".join(name.encode() + b"\0" + sha256((tmp_path / name).read_bytes()).digest()
                                for name in names)).hexdigest()

    posix = digest([readme, guide, case, sibling])
    windows = digest([case, guide, sibling, readme])
    assert hash_tree(tmp_path) == posix != windows
    verify_tree(tmp_path, posix)
    verify_tree(tmp_path, windows)
    with pytest.raises(ValueError, match="验收集已改变"):
        verify_tree(tmp_path, digest([readme, sibling, guide, case]))

    file = tmp_path / readme
    if change == "case":
        file.rename(tmp_path / readme.lower())
    elif change == "rename":
        file.rename(tmp_path / ("blind/" + readme))
    elif change == "missing":
        file.unlink()
    else:
        raw = file.read_bytes()
        file.write_bytes(raw.replace(b"\r\n", b"\n") if b"\r\n" in raw else raw.replace(b"\n", b"\r\n"))
    for expected in (posix, windows):
        with pytest.raises(ValueError, match="验收集已改变"):
            verify_tree(tmp_path, expected)


def test_all_real_tasks_have_a_red_target_green_regression_and_passing_fix():
    report = json.loads(FROZEN.read_bytes())
    verify_report(report)
    tasks = report["tasks"]
    assert len(tasks) == 20
    assert sum(len(t["instances"]) for t in tasks.values()) == 104
    assert sum(len(t["original"]["failed_instances"]) for t in tasks.values()) == 75
    assert all(t["original"]["failed_instances"] and not t["reference"]["failed_instances"]
               for t in tasks.values())
    assert [key for key, t in tasks.items() if t["original"]["hidden"]] == ["task_real_04"]
    assert [(key, req) for key, t in tasks.items() for req, state in t["reference"]["requirements"].items()
            if state != "verified"] == [("task_real_01", "space")]


def test_template_and_assembled_pytest_config_are_distinct_for_pinned_click_tasks():
    report = json.loads(FROZEN.read_bytes())
    template = (DATA / "pytest.ini").read_bytes().replace(b"\r\n", b"\n")
    plain = sha256(template).hexdigest()
    filtered = sha256(template + STRESS_EXCLUSION.encode()).hexdigest()
    assert report["pytest_template_sha256"] == plain != filtered
    for key, task in report["tasks"].items():
        click = key[-2:] in {"04", "07", "09", "11", "16", "18"}
        assert task["checks"]["pytest.ini"] == (filtered if click else plain)
        if key[-2:] in {"15", "16"}:
            assert task["changed"] == ["pyproject.toml"]
            assert "requirements_public/conftest.py" in task["checks"]


def test_thirteen_legacy_mappings_bind_only_their_own_nodes(tmp_path):
    assert len(set(TASKS + PAIRED_TASKS)) == 13
    for key in TASKS + PAIRED_TASKS:
        overlay = PUBLIC / key[-2:]
        folder = tmp_path / key
        (folder / "requirements_public").mkdir(parents=True)
        shutil.copyfile(overlay / "test_requirements.py", folder / "requirements_public/test_requirements.py")
        items = json.loads((overlay / "requirements.json").read_bytes())
        mapping = legacy_mapping(key, folder, items)
        for original, item in zip(items, mapping, strict=True):
            assert item.id == original["id"] and list(item.tests) == original["tests"]
            assert all(item.expected(node) for node in item.tests)
            assert all(name.startswith("requirements_public/test_requirements.py::") for name in item.instances)


def test_archived_false_positives_and_controls_keep_their_actual_outcomes():
    tasks = json.loads(FROZEN.read_bytes())["tasks"]
    history = {(key[-2:], arm): result for key, task in tasks.items()
               for arm, result in task.get("history", {}).items()}
    assert len(history) == 14 and all(result["public"] for result in history.values())
    assert {key for key, r in history.items() if not r["failed_instances"]} == {
        ("03", "early"), ("12", "early"), ("12", "B"),
    }
    assert {key for key, r in history.items() if r["hidden"] and r["failed_instances"]} == {
        ("02", "B"), ("03", "B"),
    }
    for arm in ("off", "retained"):
        assert history["05", arm]["failed_instances"] == [
            "requirements_public/test_threaded.py::test_threaded_series[stable-only]"]
        assert history["13", arm]["requirements"]["deferred"] == "failed"
        assert history["18", arm]["requirements"]["partial"] == "failed"
    assert history["18", "retained"]["requirements"]["manual"] == "failed"
    assert history["12", "B"]["version_key"] == history["12", "early"]["version_key"]

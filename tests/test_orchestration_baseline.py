"""公开 CI 只跑开发题预检。TELOOP_DEV30_FLASH_02=1 时另核对本机旧记录。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
DEV = {f"task_{group}{n:02}" for group, size in (("g", 24), ("c", 6)) for n in range(1, size + 1)}


def reject_private_io(event, args):
    # Windows 的 asyncio 事件循环用本机 socketpair 唤醒自身。
    if event in {"socket.getaddrinfo", "socket.sendto"} or (
        event == "socket.connect" and not (sys.platform == "win32" and args[1][0] in {"127.0.0.1", "::1"})
    ):
        raise SystemExit("离线检查尝试联网")
    if event == "subprocess.Popen":
        command = args[1] if isinstance(args[1], str) else subprocess.list2cmdline(args[1])
        if not command.startswith(("git --no-optional-locks status ", "git --no-optional-locks rev-parse ")):
            raise SystemExit("离线检查启动了预期外的命令")
    if event == "open" and isinstance(args[0], (str, bytes)):
        path = Path(os.fsdecode(args[0])).absolute()
        if {".env", ".private", "hidden_tests", "solutions", "holdouts.json"} & set(path.parts) or (
            path.is_relative_to(ROOT / ".tmp_sandbox/general")
        ):
            raise SystemExit("离线检查尝试打开私有输入")


if __name__ == "__main__":
    # 审计钩子无法解除，只在子进程内安装，且在导入被测模块前生效。
    sys.addaudithook(reject_private_io)
    module = {"manifest": "scripts.orchestration_manifest", "eval": "scripts.orchestration_eval"}[sys.argv.pop(1)]
    runpy.run_module(module, run_name="__main__")
    sys.exit(0)


def offline(command, *args):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP", "TMPDIR") if k in os.environ}
    env.update(PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    return subprocess.run(
        [sys.executable, "-B", "-m", "tests.test_orchestration_baseline", command, *args],
        cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=120,
    )


@pytest.fixture(scope="module")
def manifest():
    result = offline("manifest")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_manifest_covers_real_public_inputs(manifest):
    from agent_harness.closeout import Requirement
    from agent_harness.sandbox.patch import manifest_digest
    from scripts.orchestration_manifest import DEV_TASKS_DIGEST

    assert len(manifest["schedule"]) == 30
    requests = manifest["first_requests"]
    assert set(manifest["schedule"]) == manifest["tasks"].keys() == requests.keys() == DEV
    assert manifest["tasks_digest"] == manifest_digest(manifest["tasks"])
    assert manifest["registered_public_inputs"] == (manifest["tasks_digest"] == DEV_TASKS_DIGEST)
    assert manifest["model"] == "deepseek-flash"
    assert manifest["config"]["max_steps"] == 20 and manifest["config"]["max_requests"] == 10
    assert len({r["input_digest"] for r in requests.values()}) == 30
    assert len({r["wire"]["sha256"] for r in requests.values()}) == 30
    for name, request in requests.items():
        task = json.loads((ROOT / "benchmarks_general/v1/tasks" / name / "task.json").read_bytes())
        assert task["task_id"] == name
        assert manifest["tasks"][name]["prompt"] == sha256(task["prompt"].encode()).hexdigest()
        assert request["requirements_count"] == len(task["requirements"]) > 0
        rows = [Requirement.model_validate(r).model_dump(mode="json") for r in task["requirements"]]
        checks = json.dumps(rows, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        assert request["requirements"] == sha256(checks.encode("utf-8")).hexdigest()


def test_preflight_selects_without_sending_or_reserving_a_label(manifest, tmp_path):
    from scripts.orchestration_eval import EVALS, select_tasks

    assert list(select_tasks("all")) == manifest["schedule"]
    label = tmp_path.name[:30]
    folder = EVALS / label
    assert not folder.exists()
    result = offline("eval", "--tasks", "C06,G01", "--label", label)
    assert not folder.exists()
    if not manifest["registered_public_inputs"]:
        # 若检出时转换了换行，字节与登记不符，严格预检应拒绝。
        assert result.returncode == 2 and "公开输入" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["mode"] == "preflight" and report["requests"] == 0
    assert report["tasks"] == ["task_c06", "task_g01"]
    assert report["request_limit"] == 20 and report["model"] == manifest["model"]


@pytest.mark.parametrize("selection", ["", "G01,", "all,C01", "G24,g24", "G25", "C07"])
def test_reject_invalid_selection(selection):
    from scripts.orchestration_eval import Rejected, select_tasks

    with pytest.raises(Rejected):
        select_tasks(selection)


def test_reject_unsafe_or_missing_label():
    from scripts.orchestration_eval import Rejected, run_folder

    with pytest.raises(Rejected):
        run_folder("../")
    result = offline("eval", "--live")
    assert result.returncode == 2 and "--label" in result.stderr.splitlines()[-1]


@pytest.fixture(scope="module")
def recorded():
    if os.environ.get("TELOOP_DEV30_FLASH_02") != "1":
        pytest.skip("仅在显式指定本机 dev30 Flash 现场记录时核对")
    return ROOT / ".tmp_sandbox/general/deepseek-dev30/dev30-flash-02"


def test_recorded_requests_match_independent_replay(recorded):
    from scripts.orchestration_baseline import build_baseline
    from scripts.orchestration_replay import replay

    baseline = build_baseline(recorded)
    history = replay(recorded / "traces")
    summary, totals = baseline["summary"], history["groups"]["all"]
    assert summary["trials"] == totals["tasks"] == 30
    assert summary["passed"] == 4 and summary["total_tokens"] == 1_388_477
    assert summary["physical_requests"] == totals["responses"] == 269
    assert summary["unchanged"] == totals["no_net_change"] == 9
    assert summary["plan_only_requests"] == totals["plan_only"] == 39
    for trial in baseline["trials"]:
        row = history["tasks"][trial["task_id"].removeprefix("task_").upper()]
        assert row["responses"] == trial["physical_requests"]
        assert row["first_edit"] == trial["first_edit_step"]
        assert row["net_files"] == trial["changed_files"]


def test_recorded_receipts_reject_duplicates_gaps_and_mismatches(recorded):
    from scripts.orchestration_baseline import BaselineError, index, load, reconcile_requests

    trial = next(t for t in load(recorded / "trials.jsonl", lines=True) if t["task_id"] == "task_g01")
    events = load(recorded / "traces" / (trial["run_id"] + ".jsonl"), lines=True)
    outbound = index(load(recorded / "outbound.jsonl", lines=True), "item", "出站")
    rows = load(recorded / "receipts.jsonl", lines=True)
    with pytest.raises(BaselineError, match="回执 编号重复"):
        index(rows + rows[:1], "item", "回执")
    receipts = index(rows, "item", "回执")

    def reconcile(selected):
        return reconcile_requests(events, trial, outbound.copy(), selected, set())

    assert reconcile(receipts.copy())["physical_requests"] == trial["budget"]["physical_requests"]
    first, second = "task_g01-1", "task_g01-2"
    with pytest.raises(BaselineError, match="第 1 笔出站或回执缺失"):
        reconcile({key: row for key, row in receipts.items() if key != first})
    receipts[first], receipts[second] = receipts[second], receipts[first]
    with pytest.raises(BaselineError, match="第 1 笔出站与回执不符"):
        reconcile(receipts)

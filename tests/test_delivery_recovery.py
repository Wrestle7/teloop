"""T09 / T10。子进程真实退出，交付来源为限流题的实际编辑、正式 pytest 和私有终态。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier

from filelock import Timeout
import pytest

from agent_harness.cli import main
from agent_harness.config import AgentConfig
from agent_harness.loop.checkpoint import Checkpoint, Cursor, checkpoint_lock, load_snapshot
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.engine import initial_context
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime import delivery
from agent_harness.sandbox import patch
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.schemas import BudgetState, StopReason, ToolCall
from agent_harness.tools.development import create_exclusive
from agent_harness.trace import JsonlTraceWriter

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "benchmarks/task_01_rate_limiter"
SOURCE = "src/limiter.py"
NOTES = "docs/限流 任务.md"
TASK = json.loads((BASE / "task.json").read_bytes())["prompt"]


def dirty_repo(path: Path) -> Path:
    repo = shutil.copytree(BASE, path)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "core.autocrlf=false", "add", "--", "src"], cwd=repo, check=True)
    with (repo / SOURCE).open("ab") as out:
        out.write(b"\r\n\n")
    return repo


async def finish(path: Path, repo: Path, *, interrupt: bool = False):
    cfg = AgentConfig(trace_dir=path.parent / "traces", enable_memory=False, enable_plan_tool=False)
    spec = RunSpec.create(repo=repo, source="cli", task=TASK, config=cfg, auto_approve_pytest=True,
                          development=True, checkpoint_path=path)
    async with open_run(spec) as session:
        box = session.sandbox
        ck = Checkpoint(path, box, resume=False, binding_context=session.effective_config())
        messages, tools, *_ = await initial_context(cfg, TASK, session.registry, session.memory_bundle)
        trace = JsonlTraceWriter(cfg.trace_dir, "delivery")
        controller = CompletionController(cfg, TASK, box, session.verifier, session.policy, trace)
        with ck.lock:
            ck.start(TASK, cfg, tools, messages, session.plan_state)
            edits = (
                ("edit_file", dict(path=SOURCE, old_text="> self.max_requests:", new_text=">= self.max_requests:")),
                ("edit_file", dict(path=SOURCE, old_text="> self.window_seconds:", new_text=">= self.window_seconds:")),
                ("create_file", dict(path=NOTES, content=TASK)),
            )
            for index, (name, params) in enumerate(edits, 1):
                call = ToolCall(id=str(index), name=name, arguments_raw=json.dumps(params))
                result = await session.registry.execute(call, permission_policy=session.policy)
                assert result.ok, result.content
                controller.observe(index, call, result)
            verified = await controller.submit(len(edits) + 1)
            assert verified.passed, verified.output
            cursor = Cursor(messages=messages, turns=[], reads=[], plan_only=0, ranges={}, redundant={},
                            rejections=0, failed_calls=set(), edited=True, failures=[], closeout=controller.state)
            snapshot = ck.save(TASK, trace.run_id, BudgetState(), cursor, session.plan_state,
                               stop=StopReason.COMPLETED.value)
            if interrupt:
                os._exit(81)
            return snapshot


def _worker(phase: str, checkpoint: Path, repo: Path) -> None:
    if phase == "lock":
        print("waiting", flush=True)
        with patch.repository_lock(repo):
            os._exit(86)
    if phase == "finished":
        asyncio.run(finish(checkpoint, repo, interrupt=True))
    if phase == "flat":
        saved = load_snapshot(checkpoint).delivery
        staged = patch.export_patch(saved.changes(), checkpoint.parent / "prepared.patch",
                                    baseline_digest=saved.baseline_digest, delivery_id=saved.digest)
        create_exclusive(checkpoint.parent / "flat.patch", staged.read_bytes())
        os._exit(82)
    action, code = {
        "payload": (patch._write_payload, 83),
        "published": (delivery._publish_directory, 84),
        "write": (patch._write_target, 85),
    }[phase]

    def stop_after_return(frame, event, arg):
        if event == "return" and frame.f_code is action.__code__:
            os._exit(code)

    sys.setprofile(stop_after_return)
    if phase == "write":
        patch.inspect_patch(repo, checkpoint, write=True)
    else:
        delivery.recover_delivery(checkpoint)
    raise AssertionError("子进程没有经过预期退出点")


def worker_env(work: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("AGENT_", "OPENAI_", "ARK_", "DEEPSEEK_", "SILICONFLOW_", "QWEN_", "GROUP_MODEL_"))}
    scratch = work / "worker-temp"
    scratch.mkdir(exist_ok=True)
    env.update(PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(scratch),
               TMP=str(scratch), TEMP=str(scratch))
    return env


def crash(phase: str, path: Path, repo: Path, code: int):
    work = repo.parent if phase == "write" else path.parent
    result = subprocess.run([sys.executable, __file__, phase, str(path), str(repo)], cwd=work,
                            env=worker_env(work), capture_output=True, timeout=90)
    assert result.returncode == code, result.stderr.decode(errors="replace")


def test_repo_lock_shared_across_processes_with_different_temp_roots(tmp_path):
    repo = dirty_repo(tmp_path / "同一路径")
    with patch.repository_lock(repo):
        child = subprocess.Popen([sys.executable, __file__, "lock", str(tmp_path), str(repo)], cwd=tmp_path,
                                 env=worker_env(tmp_path), stdout=subprocess.PIPE)
        assert child.stdout.readline().strip() == b"waiting"
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0.5)
    with child:
        assert child.wait(timeout=20) == 86


def test_reserved_upgrade_path_refused_before_first_run(tmp_path):
    path = tmp_path / "run.json"
    assert main(["run", "--checkpoint", str(path), "--repo", str(BASE), "--task", TASK,
                 "--out-patch", str(path) + ".v2"]) == 1
    assert not list(tmp_path.iterdir())


def test_finished_and_torn_pair_and_published_without_registration(tmp_path):
    path = tmp_path / "run.json"
    with TemporaryDirectory(dir=tmp_path) as work:
        original = dirty_repo(Path(work) / "源 仓库")
        crash("finished", path, original, 81)
    assert not original.exists()
    snapshot = load_snapshot(path)
    frozen = snapshot.delivery
    assert frozen.public and frozen.files[NOTES].before is None
    assert frozen.changes()[SOURCE][0].endswith(b"\r\n\n")
    preserved = path.read_bytes()
    root = tmp_path / "deliveries"
    folder = root / frozen.digest
    index = root / ".index" / (frozen.digest + ".json")
    assert not root.exists()
    crash("flat", path, original, 82)
    assert (tmp_path / "flat.patch").is_file() and not (tmp_path / "flat.patch.json").exists()
    crash("payload", path, original, 83)
    assert not folder.exists() and not index.exists()
    assert len(list((root / ".staging").glob("*/bundle/changes.patch"))) == 1
    crash("published", path, original, 84)
    assert sorted(p.name for p in folder.iterdir()) == ["changes.patch", "changes.patch.json"]
    assert not index.exists()
    old = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    alias = tmp_path / "离线 交付.patch"
    with checkpoint_lock(path), pytest.raises(Timeout):
        delivery.recover_delivery(path)
    assert main(["export-patch", "--checkpoint", str(path), "--out-patch", str(alias)]) == 0
    assert json.loads(index.read_bytes())["candidate_digest"] == frozen.candidate_digest
    assert main(["run", "--resume", str(path), "--out-patch", str(alias), "--use-mcp"]) == 0
    assert path.read_bytes() == preserved
    assert old == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
    assert alias.read_bytes() == old["changes.patch"][0] == (tmp_path / "flat.patch").read_bytes()
    assert not alias.samefile(folder / "changes.patch")
    assert [p for p in root.iterdir() if not p.name.startswith(".")] == [folder]
    assert len(list((root / ".index").iterdir())) == 1
    blocked = tmp_path / "prepared.patch"
    for reserved in ("run.json", "run", "run.json.v2", "run.json.v2/export.patch", "run.json.lock"):
        with pytest.raises(delivery.DeliveryConflict):
            delivery.recover_delivery(path, out_patch=tmp_path / reserved)
    assert not Path(str(path) + ".v2").exists() and load_snapshot(path) == snapshot
    assert not Path(str(path) + ".json").exists() and blocked.read_bytes() == alias.read_bytes()
    # 首次只写出清单后可以补齐兼容路径，冲突的清单则必须原样保留。
    ready = tmp_path / "兼容路径.patch"
    sidecar = Path(str(ready) + ".json")
    sidecar.write_bytes(old["changes.patch.json"][0])
    delivery.recover_delivery(path, out_patch=ready)
    assert ready.read_bytes() == alias.read_bytes()
    conflict = tmp_path / "已有用户清单.patch"
    occupied = Path(str(conflict) + ".json")
    occupied.write_bytes((BASE / "task.json").read_bytes())
    with pytest.raises(delivery.DeliveryConflict):
        delivery.recover_delivery(path, out_patch=conflict)
    assert occupied.read_bytes() == (BASE / "task.json").read_bytes() and not conflict.exists()
    # 检查已经登记的目录也须复核字节。原有登记不能使损坏产物重新变成可交付状态。
    with (folder / "changes.patch").open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(delivery.DeliveryConflict):
        delivery.recover_delivery(path)
    assert (folder / "changes.patch").read_bytes() == alias.read_bytes() + b"\n"


def test_serialized_dirty_repo_and_reconciliation_after_write_interrupt(tmp_path):
    repo = dirty_repo(tmp_path / "源 仓库")
    path = tmp_path / "run.json"
    saved = asyncio.run(finish(path, repo))
    _, receipt = delivery.recover_delivery(path)
    new = receipt.patch
    approved = saved.delivery.changes()
    original = (repo / SOURCE).read_bytes()
    index = (repo / ".git/index").read_bytes()
    before = {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert patch.inspect_patch(repo, new) == sorted([NOTES, SOURCE])
    assert main(["apply-patch", "--repo", str(repo), "--patch", str(new), "--status"]) == 0
    assert before == {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    with (repo / SOURCE).open("ab") as out:
        out.write(b"\n")
    conflict = patch.reconcile_patch(repo, new, write=True)
    assert conflict.status == "drift" and conflict.conflicts == (SOURCE,) and not conflict.written
    assert not (repo / NOTES).exists() and (repo / SOURCE).read_bytes() == original + b"\n"
    assert (repo / ".git/index").read_bytes() == index

    partial = dirty_repo(tmp_path / "中断 仓库")
    crash("write", new, partial, 85)
    mixed = patch.reconcile_patch(partial, new, write=True)
    assert mixed.status == "mixed" and not mixed.written
    assert set(mixed.before + mixed.after) == {SOURCE, NOTES}
    assert patch.reconcile_patch(partial, new) == mixed

    clean = dirty_repo(tmp_path / "授权 仓库")
    staged = (clean / ".git/index").read_bytes()
    barrier = Barrier(2)

    def apply_once():
        barrier.wait(timeout=30)
        return patch.reconcile_patch(clean, new, write=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [work.result(timeout=60) for work in [pool.submit(apply_once), pool.submit(apply_once)]]
    assert {first.status, second.status} == {"before", "after"}
    assert first.written != second.written
    assert (clean / ".git/index").read_bytes() == staged
    assert (clean / "task.json").read_bytes() == (BASE / "task.json").read_bytes()
    assert all((clean / key).read_bytes() == pair[1] for key, pair in approved.items())
    assert main(["apply-patch", "--repo", str(clean), "--patch", str(new), "--write"]) == 0
    assert (clean / ".git/index").read_bytes() == staged


async def test_no_net_change_does_not_create_an_artifact(tmp_path):
    spec = RunSpec.create(source="cli", repo=BASE, config=AgentConfig(), task=TASK)
    async with open_run(spec) as session:
        frozen = patch.freeze_delivery(freeze_candidate(session.sandbox), run_id="no-change",
                                      stop_reason=StopReason.MAX_STEPS.value, closeout=None)
    assert delivery.publish_delivery(frozen, tmp_path / "store", out_patch=tmp_path / "empty.patch") is None
    assert not (tmp_path / "store").exists() and not (tmp_path / "empty.patch").exists()


if __name__ == "__main__":
    _worker(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))

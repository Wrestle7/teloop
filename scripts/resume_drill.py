import asyncio
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import perf_counter_ns

from agent_harness.cli import _execute_agent_run
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import run_hidden_tests_holdout
from agent_harness.loop import PytestCompletionVerifier
from agent_harness.loop.checkpoint import Checkpoint, ToolReceipt, load_snapshot, tool_request_message
from agent_harness.runtime.budget import BudgetLedger
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.patch import inspect_patch
from agent_harness.tools import AutoApprovePolicy, create_builtin_registry
from agent_harness.trace import read_trace


REPO = Path("benchmarks/task_02_ini_parser")
TASK = (
    "开发任务。先用 update_plan 制定计划。修复 INI 解析器，让双引号内的 # 和 ; 字符原样保留，"
    "引号外支持两种行尾注释。用 create_file 新增 tests/test_semicolon.py，"
    "包含带引号的分号和引号外分号注释的回归测试。保留现有测试。"
    "用 run_command 的 python_syntax 检查修改过的源码，再跑 run_pytest 验证全套测试，更新计划并交付。"
)


async def child(out: Path, stage: str):
    confirmed_edit = None

    def watch(event):
        nonlocal confirmed_edit
        if (stage == "during" and event.event_type == "tool_result"
                and event.payload["ok"] and event.payload["name"] in {"edit_file", "create_file"}):
            confirmed_edit = event.payload["tool_call_id"]
        if (confirmed_edit and event.event_type == "checkpoint_saved"
                and event.payload["phase"] == "pending" and event.payload["tool_cursor"]):
            saved = load_snapshot(out / "state.json")
            if saved.cursor.receipts[-1].tool_call_id == confirmed_edit:
                os._exit(71)
        if (stage == "after" and event.event_type == "checkpoint_saved"
                and event.payload["phase"] == "ready" and event.payload["edited"]):
            os._exit(72)

    cfg = AgentConfig.from_env(provider="deepseek", sandbox_mode="docker")
    await _execute_agent_run(cfg, REPO, TASK, development=True, auto_approve_pytest=True,
                             allow_commands=True, on_event=watch, checkpoint_path=out / "state.json",
                             resume=stage == "after", out_patch=out / "unexpected.patch")
    raise RuntimeError("未命中预期中断点")


async def main():
    root = Path("runs")
    root.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(dir=root, prefix="drill-")).resolve()
    print(out, flush=True)
    state = out / "state.json"
    dest = out / "solution.patch"
    traces = out / "traces"
    summary = []
    with tempfile.TemporaryDirectory(dir=out) as scratch:
        env = dict(os.environ, TMP=scratch, TEMP=scratch, TMPDIR=scratch, AGENT_TRACE_DIR=str(traces),
                   AGENT_ENABLE_MEMORY="false", AGENT_ENABLE_PLAN_TOOL="true",
                   AGENT_MAX_STEPS="25", AGENT_MAX_COST_USD="0.35")
        for stage, code in [("during", 71), ("after", 72)]:
            p = subprocess.run([sys.executable, __file__, stage, str(out)], env=env, timeout=300)
            if p.returncode != code:
                raise RuntimeError(f"{stage} 子进程未按预期中断 {p.returncode}")
            snapshot = load_snapshot(state)
            summary.append(dict(phase=snapshot.state, step=snapshot.budget.steps_used, exit=code,
                                tokens=snapshot.budget.total_tokens, plan=len(snapshot.history),
                                files=sorted(snapshot.files), tool_cursor=snapshot.tool_cursor))
            print(summary[-1], flush=True)
        if (summary[0]["phase"] != "pending" or summary[1]["phase"] != "ready"
                or not summary[0]["tool_cursor"] or not summary[0]["files"] or not summary[1]["plan"]
                or summary[0]["tokens"] != summary[1]["tokens"] or summary[0]["step"] != summary[1]["step"]):
            raise RuntimeError("恢复后阶段、计划或账本不一致")
        command = [sys.executable, "-m", "agent_harness.cli", "--provider", "deepseek", "run",
                   "--repo", str(REPO), "--sandbox", "docker", "--mode", "dev",
                   "--auto-approve-pytest", "--allow-commands", "--resume", str(state), "-y",
                   "--out-patch", str(dest)]
        result = subprocess.run(command, env=env, timeout=300, capture_output=True)
        if result.returncode:
            print(result.stderr.decode(errors="replace")[-600:])
            print(result.stdout.decode(errors="replace")[-500:])
            raise RuntimeError("CLI 续跑失败")
    end = load_snapshot(state)
    events = [ev for trace in traces.glob("*.jsonl") for ev in read_trace(trace)]
    paid = sum(e.payload["usage"]["total_tokens"] for e in events if e.event_type == "llm_response")
    if end.stop != "completed" or paid != end.budget.total_tokens:
        raise RuntimeError("中断前后模型账本不一致")
    if (sum(e.event_type == "run_resumed" for e in events) != 2
            or sum(e.event_type == "response_recovered" for e in events) != 1):
        raise RuntimeError("恢复链不完整")
    executed = [e.payload["tool_call_id"] for e in events if e.event_type == "tool_result"]
    if len(executed) != len(set(executed)):
        raise RuntimeError("已确认工具被重复执行")
    if not any(e.event_type == "tool_result" and e.payload["name"] == "run_command"
               and e.payload["ok"] for e in events):
        raise RuntimeError("未实际完成受控命令")
    with SandboxWorkspace(REPO, mode="docker") as box:
        changed = inspect_patch(box.root, dest, write=True)
        public = await PytestCompletionVerifier(box).verify()
        hidden, reason = await run_hidden_tests_holdout(REPO, box.root, sandbox=box)
        if not (public.passed and hidden and {"tests/test_semicolon.py", "src/parser.py"} <= set(changed)):
            raise RuntimeError(f"交付验证不通过 {public.reason} {reason} {changed}")
        added = await box.run_pytest(["-q", "tests/test_semicolon.py"], timeout_sec=30)
        if added.exit_code != 0:
            raise RuntimeError("新增回归文件未独立通过 pytest")
    summary.append(dict(phase=end.state, tokens=paid, step=end.budget.steps_used, files=changed,
                        plan=len(end.history), verifier=reason, estimate=end.budget.total_cost_usd,
                        added_test_passed=True, recovered_responses=1,
                        command_ok=any(e.event_type == "tool_result" and e.payload["name"] == "run_command"
                                       and e.payload["ok"] for e in events)))
    print(summary[-1])
    (out / "drill.json").write_text(json.dumps(summary, indent=2), encoding="utf8")


async def compare(path: Path) -> None:
    """只取真实 V1 的同一轮输入。用同一 V2 写入器隔离比较写入频率，绝不自动运行任意归档。"""
    old = load_snapshot(path, follow_upgrade=False)
    response = old.response
    if (old.version != 1 or old.state != "pending" or response is None or old.files
            or [t.name for t in response.tool_calls] != ["edit_file", "run_pytest"]):
        raise ValueError("需要限流器单轮编辑和测试的原始 V1 pending 快照")
    edit, test = response.tool_calls
    if (json.loads(edit.arguments_raw) != {
            "path": "src/limiter.py", "old_text": "if len(bucket) > self.max_requests:",
            "new_text": "if len(bucket) >= self.max_requests:"}
            or json.loads(test.arguments_raw) != {"target": "tests/test_limiter.py::test_enforces_exact_max_requests"}):
        raise ValueError("仅支持限流器配额边界这一组已知工具输入")
    source = REPO.parent / "task_01_rate_limiter"
    samples = {"round": [], "tool": []}
    for i in range(5):
        for strategy in (("round", "tool") if i % 2 == 0 else ("tool", "round")):
            with SandboxWorkspace(source) as box:
                dest = box.root.parent / "compare.json"
                cfg = AgentConfig(enable_plan_tool=False, enable_memory=False)
                checkpoint = Checkpoint(dest, box, resume=False)
                cursor = old.cursor.model_copy(deep=True)
                budget = old.budget.model_copy(deep=True)
                ledger = BudgetLedger(cfg, budget, legacy=True)
                registry = create_builtin_registry(box)
                times, sizes = [], []

                def write(*, ready=False, in_flight=None):
                    started = perf_counter_ns()
                    checkpoint.save(old.task, old.run_id, budget, cursor, None, None if ready else response,
                                    ledger=ledger.snapshot(), in_flight=in_flight)
                    times.append(perf_counter_ns() - started)
                    sizes.append(dest.stat().st_size)

                with checkpoint.lock:
                    checkpoint.start(old.task, cfg, registry.to_openai_tools(), cursor.messages, None)
                    write()
                    cursor.messages.append(tool_request_message(response))
                    for call in response.tool_calls:
                        before = None
                        if strategy == "tool" and call is test:
                            before = lambda: write(in_flight=f"{test.name}:{test.id}")
                        result = await registry.execute(call, permission_policy=AutoApprovePolicy(),
                                                        before_execute=before)
                        if not result.ok:
                            raise RuntimeError(f"真实工具执行失败 {call.name} {result.error_type}")
                        cursor.messages.append({"role": "tool", "tool_call_id": call.id, "content": result.content})
                        cursor.receipts.append(ToolReceipt(tool_call_id=call.id, name=call.name, ok=result.ok,
                                                           error_type=result.error_type, exit_code=result.exit_code))
                        if strategy == "tool":
                            write()
                        if call is edit:
                            middle = load_snapshot(dest)
                            if bool(middle.files) != (strategy == "tool") or middle.tool_cursor != int(strategy == "tool"):
                                raise RuntimeError("编辑完成时可恢复的游标或文件不符合预期")
                    cursor.receipts.clear()
                    write(ready=True)
                    end = load_snapshot(dest)
                    if (end.files["src/limiter.py"].encode("utf8") != (box.root / "src/limiter.py").read_bytes()
                            or end.budget.total_tokens != old.budget.total_tokens):
                        raise RuntimeError("本轮最终文件或用量不一致")
                samples[strategy].append((len(times), sum(sizes), round(sum(times) / 1_000_000, 3)))
    print(json.dumps({key: {"samples": rows, "median_writes_bytes_ms": [median(col) for col in zip(*rows)]}
                      for key, rows in samples.items()}, indent=2))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        asyncio.run(main())
    elif len(sys.argv) == 3 and sys.argv[1] in ("during", "after"):
        asyncio.run(child(Path(sys.argv[2]), sys.argv[1]))
    elif len(sys.argv) == 3 and sys.argv[1] == "--compare":
        asyncio.run(compare(Path(sys.argv[2])))
    else:
        raise SystemExit("用法 python scripts/resume_drill.py [--compare 原始限流器V1快照]")

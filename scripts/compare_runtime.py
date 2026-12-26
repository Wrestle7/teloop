"""在同一份真实任务上比较直接 await 和 LangGraph 的调度。仅对照环境安装 LangGraph。"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
from statistics import median
import tempfile
from time import perf_counter_ns
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith.run_helpers import tracing_context

from agent_harness.config import AgentConfig
from agent_harness.evals import load_benchmark_tasks
from agent_harness.runtime import RunSession, RunSpec, open_run
from agent_harness.schemas import ToolCall
from agent_harness.tools.permissions import PermissionLevel

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = "tests/test_parser.py"


class State(TypedDict, total=False):
    source: str
    read_sha256: str
    protected: bool
    selected_exit: int
    public_reason: str


async def read_source(state: State, session: RunSession) -> State:
    result = await session.registry.execute(
        ToolCall(id="read", name="read_file", arguments_raw=json.dumps({"path": state["source"]})),
        permission_policy=session.policy,
    )
    if not result.ok or "def parse_ini(" not in result.content:
        raise RuntimeError(result.content)
    return {"read_sha256": sha256(result.content.encode()).hexdigest()}


async def check_guard(state: State, session: RunSession) -> State:
    decision = await session.policy.authorize("edit_file", PermissionLevel.WORKSPACE_WRITE, {"path": PUBLIC})
    if decision.allowed:
        raise RuntimeError("公开测试缺少写保护")
    return {"protected": True}


async def check_selected(state: State, session: RunSession) -> State:
    target = PUBLIC + "::test_basic_sections_and_comments"
    result = await session.registry.execute(
        ToolCall(id="selected", name="run_pytest", arguments_raw=json.dumps({"target": target})),
        permission_policy=session.policy,
    )
    if not result.ok or result.exit_code != 0:
        raise RuntimeError(result.content)
    return {"selected_exit": result.exit_code}


async def check_all(state: State, session: RunSession) -> State:
    result = await session.verifier.verify()
    # 原始任务只有局部用例通过，检查两条已知回归，避免将环境错误当作有效观测。
    cases = ("test_preserves_equals_signs_in_values", "test_preserves_hash_inside_double_quotes")
    if result.reason != "pytest_failed" or result.exit_code != 1 or not all(c in result.output for c in cases):
        raise RuntimeError(result.output)
    return {"public_reason": result.reason}


STEPS = (read_source, check_guard, check_selected, check_all)


@dataclass
class Probe:
    session: RunSession
    work_ns: int = 0

    async def call(self, step, state: State) -> State:
        start = perf_counter_ns()
        update = await step(state, self.session)
        self.work_ns += perf_counter_ns() - start
        return update


def graph_node(step):
    async def invoke(state: State, runtime: Runtime[Probe]) -> State:
        return await runtime.context.call(step, state)
    return invoke


def compile_graph():
    builder = StateGraph(State, context_schema=Probe)
    previous = START
    for step in STEPS:
        builder.add_node(step.__name__, graph_node(step))
        builder.add_edge(previous, step.__name__)
        previous = step.__name__
    builder.add_edge(previous, END)
    return builder.compile()


async def trial(spec: RunSpec, graph) -> tuple[State, dict]:
    start = perf_counter_ns()
    async with open_run(spec) as session:
        root = session.sandbox.root
        if (root / "hidden_tests").exists():
            raise RuntimeError("隐藏测试进入公开副本")
        probe = Probe(session)
        state: State = {"source": "src/parser.py"}
        dispatch = perf_counter_ns()
        if graph is None:
            for step in STEPS:
                state.update(await probe.call(step, state))
        else:
            state = await graph.ainvoke(state, context=probe)
        end = perf_counter_ns()
    closed = perf_counter_ns()
    if root.exists() or set(state) != set(State.__annotations__):
        raise RuntimeError("任务状态不完整或副本未清理")
    return state, {
        "setup_ms": (dispatch - start) / 1e6,
        "work_ms": probe.work_ns / 1e6,
        "dispatch_ms": (end - dispatch - probe.work_ns) / 1e6,
        "cleanup_ms": (closed - end) / 1e6,
        "total_ms": (closed - start) / 1e6,
    }


async def compare(pairs: int, work: Path) -> dict:
    task = next(t for t in load_benchmark_tasks(ROOT / "benchmarks") if t.task_id == "task_02_ini_parser")
    config = AgentConfig(trace_dir=work, memory_file=work / "memory.jsonl")
    start = perf_counter_ns()
    graph = compile_graph()
    compile_ms = (perf_counter_ns() - start) / 1e6
    arms = {"native": None, "langgraph": graph}
    rows, reference = [], None
    for index in range(pairs + 1):
        pair = {}
        for name in (arms if index % 2 else reversed(arms)):
            spec = RunSpec.create(source="cli", config=config, repo=task.repo_path, task=task.prompt,
                                  auto_approve_pytest=True)
            state, pair[name] = await trial(spec, arms[name])
            if reference is None:
                reference = state
            if state != reference:
                raise RuntimeError("同一任务的检查证据不一致")
        if index:
            rows.append(pair)
    metrics = rows[0]["native"].keys()
    return {
        "python": platform.python_version(), "platform": platform.system(),
        "pytest": version("pytest"), "langgraph": version("langgraph"),
        "task_id": task.task_id, "warmup_pairs": 1, "pairs": pairs, "evidence": reference,
        "compile_ms": compile_ms,
        "medians": {arm: {k: median(row[arm][k] for row in rows) for k in metrics} for arm in arms},
        "median_graph_minus_native_ms": {
            k: median(row["langgraph"][k] - row["native"][k] for row in rows) for k in metrics
        },
        "rows": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=8, help="预热后按交替顺序执行的配对数")
    args = parser.parse_args()
    if args.pairs <= 0 or args.pairs % 2:
        parser.error("--pairs 必须是正偶数，以平衡执行顺序")
    work = ROOT / ".tmp_sandbox" / "upgrade" / "c2"
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as folder, tracing_context(enabled=False):
        os.environ.update(TMP=folder, TEMP=folder, TMPDIR=folder)
        tempfile.tempdir = folder
        print(json.dumps(asyncio.run(compare(args.pairs, Path(folder))), ensure_ascii=False, indent=2))

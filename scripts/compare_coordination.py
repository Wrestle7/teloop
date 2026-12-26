"""四种真实只读调度。通过相同的账本准入，撤销预占，不发起模型调用。"""
from __future__ import annotations

import argparse
import asyncio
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
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith.run_helpers import tracing_context

from agent_harness.config import AgentConfig
from agent_harness.loop.evidence import EvidenceBook
from agent_harness.loop.explorer import exploration_tools
from agent_harness.runtime import RunSession, RunSpec, open_run
from agent_harness.runtime.budget import BudgetLedger
from agent_harness.runtime.coordination import BRANCHES, run_siblings
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.schemas import BudgetState, ToolCall
from agent_harness.tools.permissions import DenyHighRiskPolicy


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "benchmarks" / "task_02_ini_parser"
PROMPT = json.loads((SOURCE / "task.json").read_text(encoding="utf8"))["prompt"]
PATHS = dict(zip(BRANCHES, ("src/parser.py", "tests/test_parser.py"), strict=True))


class Probe:
    def __init__(self, session: RunSession, single: bool):
        self.session, self.single = session, single
        self.ledger = BudgetLedger(session.spec.config, BudgetState())
        self.results = {}
        self.active = self.peak = 0
        nodes = ["explorer"] if single else BRANCHES
        self.registries = {n: exploration_tools(session.registry) for n in nodes}
        self.books = {n: EvidenceBook(session.sandbox, node=n) for n in nodes}

    async def read(self, lane: str) -> None:
        node = "explorer" if self.single else lane
        registry, book = self.registries[node], self.books[node]
        output = []
        for turn, start in enumerate((1, 16), start=1):
            step = turn + (2 if self.single and lane == BRANCHES[1] else 0)
            entry = await self.ledger.reserve(node, step, [{"role": "user", "content": PROMPT}],
                                              registry.to_openai_tools())
            await self.ledger.abandon(entry.request_id)
            args = {"path": PATHS[lane], "start_line": start, "end_line": start + 14}
            call = ToolCall(id=uuid4().hex, name="read_file", arguments_raw=json.dumps(args))
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                result = await registry.execute(call, permission_policy=DenyHighRiskPolicy())
            finally:
                self.active -= 1
            keys = book.observe(call, result.content)
            if not result.ok or len(keys) != 1:
                raise RuntimeError("既有公开题目的实际只读结果不完整")
            output.append((book.items[keys[0]].location, sha256(result.content.encode()).hexdigest()))
        self.results[lane] = output


class State(TypedDict, total=False):
    implementation: bool
    behavior: bool


def build_graph():
    async def implementation(state: State, runtime: Runtime[Probe]) -> State:
        await runtime.context.read(BRANCHES[0])
        return {"implementation": True}

    async def behavior(state: State, runtime: Runtime[Probe]) -> State:
        await runtime.context.read(BRANCHES[1])
        return {"behavior": True}

    graph = StateGraph(State, context_schema=Probe)
    for name, func in zip(BRANCHES, (implementation, behavior), strict=True):
        graph.add_node(name, func)
        graph.add_edge(START, name)
        graph.add_edge(name, END)
    return graph.compile()


async def compare(rounds: int, folder: Path) -> dict:
    cfg = AgentConfig(max_steps=10, max_requests=10, input_token_upper_bound=32768,
                      enable_plan_tool=False, enable_memory=False, trace_dir=folder)
    spec = RunSpec.create(source="cli", config=cfg, repo=SOURCE, task=PROMPT, use_mcp=True)
    started = perf_counter_ns()
    graph = build_graph()
    compile_ms = (perf_counter_ns() - started) / 1e6
    arms = ["single", "serial_pair", "asyncio_pair", "langgraph_pair"]
    rows, reference = [], None
    async with open_run(spec) as session:
        digest = freeze_candidate(session.sandbox).digest
        for index in range(rounds + 1):
            offset = index % len(arms)
            row = {}
            for arm in arms[offset:] + arms[:offset]:
                probe = Probe(session, arm == "single")
                started = perf_counter_ns()
                probe.ledger.assistant_admission("explorer" if probe.single else "explore_a")
                if arm == "asyncio_pair":
                    await run_siblings("compare", list(BRANCHES), probe.read)
                elif arm == "langgraph_pair":
                    result = await graph.ainvoke({}, context=probe)
                    if not result.get("implementation") or not result.get("behavior"):
                        raise RuntimeError("分支未完成")
                else:
                    for lane in BRANCHES:
                        await probe.read(lane)
                elapsed = (perf_counter_ns() - started) / 1e6
                budget = probe.ledger.budget
                if (budget.steps_used != 4 or budget.physical_requests or budget.reserved_cost_usd
                        or freeze_candidate(session.sandbox).digest != digest):
                    raise RuntimeError("工作量、实际外发次数或只读版本不一致")
                reference = reference or probe.results
                if reference != probe.results:
                    raise RuntimeError("只读工具实际输出不同")
                row[arm] = {"ms": elapsed, "peak": probe.peak}
            if index:
                rows.append(row)
    return {
        "python": platform.python_version(), "platform": platform.system(), "langgraph": version("langgraph"),
        "rounds": rounds, "warmup": 1, "graph_compile_ms": compile_ms, "evidence": reference,
        "medians": {arm: {metric: median(r[arm][metric] for r in rows) for metric in ("ms", "peak")}
                    for arm in arms},
        "rows": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=12)
    args = parser.parse_args()
    if args.rounds <= 0 or args.rounds % 4:
        parser.error("轮数必须是 4 的正倍数以平衡次序")
    directory = ROOT / ".tmp_sandbox" / "upgrade" / "a6"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as temp, tracing_context(enabled=False):
        os.environ.update(TEMP=temp, TMP=temp, TMPDIR=temp)
        tempfile.tempdir = temp
        report = asyncio.run(compare(args.rounds, Path(temp)))
    (directory / "coordination.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps({k: v for k, v in report.items() if k not in {"rows", "evidence"}}, indent=2))

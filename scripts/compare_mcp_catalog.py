"""同一公开源文件，分别以进程内、内置只读 MCP、预登记的官方文件服务读取。"""
import argparse
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

from agent_harness.sandbox import SandboxWorkspace
from agent_harness.schemas import ToolCall
from agent_harness.tools import AutoApprovePolicy, create_builtin_registry
from agent_harness.tools.mcp_catalog import MCPServer, attach_server


REPO = Path(__file__).resolve().parents[1] / "benchmarks/task_01_rate_limiter"
PATH = "src/limiter.py"


async def measure(kind, external, count):
    with SandboxWorkspace(REPO) as box:
        raw = (box.root / PATH).read_bytes()
        lines = raw.decode("utf8").splitlines()
        numbered = [f"L{n}: {line}" for n, line in enumerate(lines, 1)]
        policy = AutoApprovePolicy()
        started = perf_counter()
        async with AsyncExitStack() as stack:
            registry = create_builtin_registry(box)
            tool = "read_file"
            if kind != "direct":
                spec = external if kind == "external" else None
                report = await attach_server(stack, spec, box, registry, 30)
                if spec:
                    tool = spec.alias("read_text_file")
                assert tool in report["loaded"] and report["available"]
            ready = perf_counter()

            async def read():
                call = ToolCall(id=uuid4().hex, name=tool, arguments_raw=json.dumps({"path": PATH}))
                result = await registry.execute(call, permission_policy=policy)
                assert result.ok, result.error_type
                if kind == "external":
                    assert result.content.splitlines() == lines
                else:
                    assert result.content.splitlines()[1:] == numbered

            await read()
            warmed = perf_counter()
            for _ in range(count):
                await read()
            sequential = perf_counter()
            for _ in range(count // 4):
                await asyncio.gather(*(read() for _ in range(4)))
            concurrent = perf_counter()
        closed = perf_counter()
        assert (box.root / PATH).read_bytes() == raw
        return dict(load_ms=(ready-started)*1000, first_ms=(warmed-ready)*1000,
                    serial_ms=(sequential-warmed)*1000, parallel_ms=(concurrent-sequential)*1000,
                    close_ms=(closed-concurrent)*1000)


async def benchmark(args):
    if args.calls < 4 or args.calls % 4 or args.rounds < 1:
        raise ValueError("调用次数须为 4 的正整数倍，轮数至少 1")
    node, entry = args.node.resolve(strict=True), args.entry.resolve(strict=True)
    package = json.loads((entry.parents[1] / "package.json").read_text(encoding="utf8"))
    if package["name"] != "@modelcontextprotocol/server-filesystem":
        raise ValueError("请指定已安装的官方文件服务入口文件")
    external = MCPServer(id="docs", command=str(node), args=(str(entry), "--read-only", "{workspace}"),
                         permissions={"read_text_file": "read_only"})
    methods = ["direct", "builtin", "external"]
    times = {kind: [] for kind in methods}
    for i in range(args.rounds):
        for kind in methods[i % 3:] + methods[:i % 3]:
            times[kind].append(await measure(kind, external, args.calls))
    result = {kind: {key: round(median(r[key] for r in runs), 3) for key in runs[0]}
              for kind, runs in times.items()}
    print(json.dumps(dict(version=package["version"], rounds=args.rounds, calls=args.calls,
                          sha256=sha256((REPO / PATH).read_bytes()).hexdigest(), medians=result), indent=2))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--node", type=Path, required=True)
    cli.add_argument("--entry", type=Path, required=True)
    cli.add_argument("--rounds", type=int, default=3)
    cli.add_argument("--calls", type=int, default=12)
    asyncio.run(benchmark(cli.parse_args()))

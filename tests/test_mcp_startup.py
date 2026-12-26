"""在真实 stdio 子进程已启动、初始化尚未完成时取消连接。"""

import asyncio
from contextlib import AsyncExitStack
import csv
import os
from pathlib import Path
import subprocess
import sys

from filelock import FileLock, Timeout
import pytest

from agent_harness.sandbox import SandboxWorkspace
from agent_harness.tools import StdioMCPClient
from agent_harness.tools.mcp_server import build_readonly_mcp_server


def serve(repo: Path, work: Path) -> None:
    # 只在启动时同步，实际协议、工具和进程生命周期都来自项目的 FastMCP 服务。
    server = build_readonly_mcp_server(repo)
    with FileLock(work / "alive.lock"):
        (work / "server.pid").write_text(str(os.getpid()), encoding="ascii")
        with FileLock(work / "handshake.lock", timeout=30):
            pass
        server.run(transport="stdio")


def process_exists(pid: int) -> bool:
    if os.name == "nt":
        lines = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], text=True, errors="replace",
        ).splitlines()
        return any(len(row) > 1 and row[1] == str(pid) for row in csv.reader(lines))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path(sys.argv[2]))
    raise SystemExit(0)


async def test_cancel_during_mcp_handshake_reaps_child_and_releases_workspace(tmp_path):
    repo = Path(__file__).resolve().parents[1] / "benchmarks" / "task_02_ini_parser"
    pid_file = tmp_path / "server.pid"
    alive = FileLock(tmp_path / "alive.lock", timeout=0)
    roots = []

    async def connect():
        with SandboxWorkspace(repo) as sandbox:
            roots.append(sandbox.root)
            client = StdioMCPClient.for_readonly_sandbox(sandbox.root)
            client.server_params.args = [str(Path(__file__).resolve()), str(sandbox.root), str(tmp_path)]
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(client)
                pytest.fail("握手完成前应已取消")

    async with asyncio.timeout(45), asyncio.TaskGroup() as tasks:
        with FileLock(tmp_path / "handshake.lock"):
            task = tasks.create_task(connect())
            while not pid_file.exists() or not pid_file.read_text(encoding="ascii").isdigit():
                await asyncio.sleep(0.01)
            pid = int(pid_file.read_text(encoding="ascii"))
            assert pid > 0 and pid != os.getpid() and process_exists(pid)
            assert roots[0].is_dir()
            with pytest.raises(Timeout), alive:
                pytest.fail("记录 PID 的服务应仍在运行")
            task.cancel()
    with pytest.raises(asyncio.CancelledError):
        task.result()
    assert not roots[0].exists()
    assert not process_exists(pid)
    with alive:
        assert task.cancelled()

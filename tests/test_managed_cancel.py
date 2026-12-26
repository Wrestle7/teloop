"""真实进程树、容器和 stdio 会话的运行中取消。"""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.docker import check_docker_available, run_command_in_docker
from agent_harness.sandbox.process import run_subprocess_in_sandbox
from agent_harness.tools import StdioMCPClient
from tests.test_mcp_startup import process_exists


REPO = Path(__file__).resolve().parents[1] / "benchmarks" / "task_02_ini_parser"
TARGET = "tests/test_parser.py::test_basic_sections_and_comments"


if __name__ == "__main__":
    # 独立父进程持有真实 stdio 服务的 stdin，直到沙盒进程树被取消。
    with subprocess.Popen(
        [sys.executable, "-m", "agent_harness.tools.mcp_server", "--sandbox-root", str(Path.cwd())],
        stdin=subprocess.PIPE,
    ) as child:
        Path(sys.argv[1]).write_text(f"{os.getpid()} {child.pid}", encoding="ascii")
        raise SystemExit(child.wait(timeout=45))


async def _cancel(task: asyncio.Task, label: str):
    then = time.perf_counter()
    assert task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    print(f"{label} cancellation_ms={(time.perf_counter() - then) * 1000:.1f}")


async def test_live_process_tree_cancel_and_reuse_workspace(tmp_path):
    marker = tmp_path / "tree.pids"
    with SandboxWorkspace(REPO) as box:
        root = box.root
        async with asyncio.timeout(45), asyncio.TaskGroup() as group:
            proc = group.create_task(run_subprocess_in_sandbox(
                [sys.executable, str(Path(__file__).resolve()), str(marker)], cwd=box.root,
                timeout_sec=45, env={"PYTHONPATH": os.pathsep.join(sys.path)},
            ))
            while not marker.exists() or len(marker.read_text(encoding="ascii").split()) < 2:
                await asyncio.sleep(0.02)
            pids = [int(p) for p in marker.read_text(encoding="ascii").split()]
            assert all(process_exists(p) for p in pids)
            await _cancel(proc, "process_tree")
            async with asyncio.timeout(5):
                while any(process_exists(p) for p in pids):
                    await asyncio.sleep(0.05)
        assert (await box.run_pytest([TARGET], timeout_sec=30)).exit_code == 0
    assert not root.exists()


async def test_live_mcp_call_cancel(tmp_path):
    ready = asyncio.Event()
    with SandboxWorkspace(REPO) as box:
        root = box.root
        client = StdioMCPClient.for_readonly_sandbox(root)
        server = Path(__file__).with_name("test_mcp_startup.py").resolve()
        client.server_params.args = [str(server), str(root), str(tmp_path)]

        async def read_files():
            async with client:
                while True:
                    result = await client.call_tool("read_file", {"path": "src/parser.py"})
                    assert result.ok and "def " in result.content
                    ready.set()

        async with asyncio.timeout(45), asyncio.TaskGroup() as group:
            stream = group.create_task(read_files())
            await ready.wait()
            pid = int((tmp_path / "server.pid").read_text(encoding="ascii"))
            assert process_exists(pid)
            await _cancel(stream, "mcp")
        assert not process_exists(pid)
        assert (await box.run_pytest([TARGET], timeout_sec=30)).exit_code == 0
    assert not root.exists()


def _docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=8)


def _own_container(folder: str) -> str | None:
    for cid in _docker("ps", "--filter", "name=agent-sb-", "--format", "{{.ID}}").splitlines():
        try:
            if folder in _docker("inspect", "--format", "{{json .Mounts}}", cid):
                return cid
        except subprocess.CalledProcessError:
            continue
    return None


async def test_live_docker_cancel_and_reuse_workspace():
    if not check_docker_available().ready:
        pytest.skip("需要本机已构建的沙盒镜像")
    with SandboxWorkspace(REPO, mode="docker") as box:
        root = box.root
        async with asyncio.timeout(45), asyncio.TaskGroup() as group:
            task = group.create_task(run_command_in_docker(
                ["python", "-m", "http.server", "--bind", "127.0.0.1", "--directory", "/workspace/src"],
                cwd=root, timeout_sec=45,
                env={key: "/teloop-pytest" for key in ("TMP", "TEMP", "TMPDIR")},
            ))
            while not (cid := await asyncio.to_thread(_own_container, root.parent.name)):
                assert not task.done()
                await asyncio.sleep(0.05)
            await _cancel(task, "docker")
            assert not _docker("ps", "-a", "--filter", f"id={cid}", "-q").strip()
        assert (await box.run_pytest([TARGET], timeout_sec=30)).exit_code == 0
    assert not root.exists()

"""v2 模块 4：FastAPI + SSE 服务化、白名单/限流防护、SQLite 持久化与客户端断连全链路清理单测。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from agent_harness.config import AgentConfig
from agent_harness.loop import LLMResponse
from agent_harness.sandbox import SandboxWorkspace, run_subprocess_in_sandbox
from agent_harness.schemas import TokenUsage, ToolCall
from agent_harness.server import create_app
from agent_harness.trace import read_trace


def _make_mini_repo(root: Path, name: str = "demo_repo") -> Path:
    repo = root / name
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8", newline="\n")
    (repo / "tests" / "test_calc.py").write_text(
        "from src.calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    return repo


def _parse_sse_text(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = ""
    for line in raw.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and cur_event:
            payload = json.loads(line.split(":", 1)[1].strip())
            events.append((cur_event, payload))
            cur_event = ""
    return events


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _live_uvicorn_server(app: Any) -> AsyncIterator[str]:
    """在本地随机空闲端口启动真实 Uvicorn HTTP 服务器（用于验证真实 TCP SSE 流与客户端断连清理）。"""
    port = _pick_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    srv_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(srv_task, timeout=5.0)


def _is_pid_alive(pid: int) -> bool:
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in res.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@pytest.mark.parametrize("use_mcp", [False, True], ids=["builtin", "stdio-mcp"])
def test_sse_stream_end_to_end_and_sqlite_persistence(tmp_path: Path, use_mcp: bool) -> None:
    """端到端跑通 POST /api/v1/runs/stream SSE 推流、沙盒自动清理与 SQLite 历史查询。"""
    allowed = tmp_path / "allowed"
    repo = _make_mini_repo(allowed)
    db_path = tmp_path / "server.db"
    created_sandboxes: list[Path] = []
    usage = TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120, cost_usd=0.0005)

    class _FixLLM:
        def __init__(self) -> None:
            self.step = 0
            self.closed = False

        async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
            self.step += 1
            if self.step == 1:
                read_schema = next(tool["function"] for tool in tools if tool["function"]["name"] == "read_file")
                assert ("通过 MCP" in read_schema["description"]) == use_mcp
                return LLMResponse(
                    tool_calls=[
                        ToolCall(id="r1", name="read_file", arguments_raw='{"path":"src/calc.py"}'),
                        ToolCall(
                            id="e1",
                            name="edit_file",
                            arguments_raw=json.dumps(
                                {"path": "src/calc.py", "old_text": "return a - b", "new_text": "return a + b"}
                            ),
                        )
                    ],
                    usage=usage,
                )
            return LLMResponse(content="已修复加法 Bug！", usage=usage)

        async def aclose(self) -> None:
            self.closed = True

    llm_instances: list[_FixLLM] = []

    def _factory(_: AgentConfig) -> _FixLLM:
        inst = _FixLLM()
        llm_instances.append(inst)
        return inst

    app = create_app(
        base_config=AgentConfig(trace_dir=tmp_path / "traces", max_steps=6),
        allowed_repo_roots=[allowed],
        db_path=db_path,
        llm_factory=_factory,
        on_sandbox_created=created_sandboxes.append,
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/api/v1/runs/stream",
                json={"repo_path": str(repo), "task": "修复 calc.py Bug", "use_mcp": use_mcp},
            )
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]
            run_id = resp.headers["x-run-id"]

            events = _parse_sse_text(resp.text)
            ev_names = [name for name, _ in events]
            assert ev_names[0] == "stream_opened"
            assert "run_started" in ev_names
            assert "tool_result" in ev_names
            read_result = next(data["payload"] for name, data in events
                               if name == "tool_result" and data["payload"]["tool_call_id"] == "r1")
            assert read_result["ok"] and "return a - b" in read_result["content"]
            assert "verifier_check" in ev_names
            assert ev_names[-1] == "run_summary"

            # 验证资源清理：沙盒目录已删、LLM 连接池已关、活跃任务清零
            assert len(created_sandboxes) == 1
            assert not created_sandboxes[0].exists()
            assert llm_instances[0].closed is True

            health = (await client.get("/health")).json()
            assert health["active_runs"] == 0

            # 验证 SQLite 持久化记录可查
            detail = await client.get(f"/api/v1/runs/{run_id}")
            assert detail.status_code == 200
            rec = detail.json()
            assert rec["status"] == "completed"
            assert rec["stop_reason"] == "completed"
            assert rec["steps_used"] == 2
            assert rec["total_tokens"] == 240

            listing = (await client.get("/api/v1/runs")).json()
            assert any(item["run_id"] == run_id for item in listing)

    asyncio.run(_run())


def test_server_rejects_out_of_whitelist_repo_with_403_and_missing_with_404(tmp_path: Path) -> None:
    """安全边界：越出白名单目录返 403，白名单内不存在路径返 404。"""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside_secret"
    outside.mkdir()

    app = create_app(
        base_config=AgentConfig(trace_dir=tmp_path / "traces"),
        allowed_repo_roots=[allowed],
        db_path=tmp_path / "server.db",
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r403 = await client.post(
                "/api/v1/runs/stream",
                json={"repo_path": str(outside), "task": "窃取外部文件"},
            )
            assert r403.status_code == 403

            r404 = await client.post(
                "/api/v1/runs/stream",
                json={"repo_path": str(allowed / "nonexistent"), "task": "修复"},
            )
            assert r404.status_code == 404

    asyncio.run(_run())


def test_client_disconnect_cancels_agent_cleans_sandbox_and_marks_sqlite_cancelled(tmp_path: Path) -> None:
    """故障演示核心：客户端中途断开 SSE 连接 -> 后台任务取消 + 沙盒删除 + LLM 关闭 + SQLite/Trace 落盘 cancelled。"""
    allowed = tmp_path / "allowed"
    repo = _make_mini_repo(allowed)
    db_path = tmp_path / "server.db"
    created_sandboxes: list[Path] = []
    llm_state = {"started": asyncio.Event(), "cancelled": False, "closed": False}

    class _SlowLLM:
        async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
            llm_state["started"].set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                llm_state["cancelled"] = True
                raise
            return LLMResponse(content="should never reach")

        async def aclose(self) -> None:
            llm_state["closed"] = True

    app = create_app(
        base_config=AgentConfig(trace_dir=tmp_path / "traces", max_steps=6),
        allowed_repo_roots=[allowed],
        db_path=db_path,
        poll_interval_sec=0.05,
        llm_factory=lambda _: _SlowLLM(),
        on_sandbox_created=created_sandboxes.append,
    )

    async def _run() -> None:
        async with _live_uvicorn_server(app) as base_url:
            async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
                run_id = ""
                async with client.stream(
                    "POST",
                    "/api/v1/runs/stream",
                    json={"repo_path": str(repo), "task": "慢任务断连清理测试"},
                ) as stream:
                    assert stream.status_code == 200
                    run_id = stream.headers["x-run-id"]
                    async for line in stream.aiter_lines():
                        if line.startswith("event: run_started"):
                            await asyncio.wait_for(llm_state["started"].wait(), timeout=2.0)
                            # 真实关闭 TCP SSE 连接（等价于用户直接关掉浏览器标签页）
                            break

                # 等待服务端在 <=0.3s 内检出断连并完成全链路清理
                for _ in range(30):
                    if llm_state["closed"] and not created_sandboxes[0].exists():
                        break
                    await asyncio.sleep(0.05)

                assert llm_state["cancelled"] is True
                assert llm_state["closed"] is True
                assert len(created_sandboxes) == 1
                assert not created_sandboxes[0].exists()

                health = (await client.get("/health")).json()
                assert health["active_runs"] == 0

                rec = (await client.get(f"/api/v1/runs/{run_id}")).json()
                assert rec["status"] == "cancelled"
                assert rec["stop_reason"] == "client_disconnected"

                # 校验 JSONL Trace 中准确落盘了 run_cancelled 收尾事件
                trace_file = tmp_path / "traces" / f"{run_id}.jsonl"
                assert trace_file.exists()
                ev_types = [e.event_type for e in read_trace(trace_file)]
                assert "run_cancelled" in ev_types

    asyncio.run(_run())


def test_cancelled_subprocess_kills_grandchild_and_unlocks_sandbox(tmp_path: Path) -> None:
    """取消安全回归：协程在 run_subprocess_in_sandbox 期间被 cancel 时，必须强杀孙进程树并能干净删除沙盒。"""
    repo = tmp_path / "proc_repo"
    repo.mkdir()
    pid_file = tmp_path / "grandchild.pid"
    (repo / "spawn_child.py").write_text(
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open(r'{pid_file}', 'w').write(str(p.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
        newline="\n",
    )

    async def _run() -> None:
        sb_root: Path | None = None
        with SandboxWorkspace(repo) as sb:
            sb_root = sb.root
            task = asyncio.create_task(
                run_subprocess_in_sandbox(
                    [sys.executable, "spawn_child.py"],
                    cwd=sb.root,
                    timeout_sec=30.0,
                )
            )
            # 等待孙进程启动并写下 PID
            for _ in range(40):
                if pid_file.exists() and pid_file.read_text().strip().isdigit():
                    break
                await asyncio.sleep(0.05)
            assert pid_file.exists()
            grandchild_pid = int(pid_file.read_text().strip())

            # 模拟 SSE 客户端断连触发 cancel()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

            await asyncio.sleep(0.2)
            assert _is_pid_alive(grandchild_pid) is False

        assert sb_root is not None and not sb_root.exists()

    asyncio.run(_run())


def test_server_enforces_max_concurrent_runs_with_429(tmp_path: Path) -> None:
    """并发槽位保护：超过 max_concurrent_runs 时立即返回 HTTP 429，不雪崩。"""
    allowed = tmp_path / "allowed"
    repo = _make_mini_repo(allowed)
    gate = asyncio.Event()
    started = asyncio.Event()

    class _BlockingLLM:
        async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResponse:
            started.set()
            await gate.wait()
            return LLMResponse(content="done")

    app = create_app(
        base_config=AgentConfig(trace_dir=tmp_path / "traces", max_steps=3),
        allowed_repo_roots=[allowed],
        db_path=tmp_path / "server.db",
        max_concurrent_runs=1,
        poll_interval_sec=0.05,
        llm_factory=lambda _: _BlockingLLM(),
    )

    async def _run() -> None:
        async with _live_uvicorn_server(app) as base_url:
            async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
                s1_opened = asyncio.Event()

                async def _hold_stream_open() -> None:
                    async with client.stream(
                        "POST",
                        "/api/v1/runs/stream",
                        json={"repo_path": str(repo), "task": "占位请求"},
                    ) as s1:
                        assert s1.status_code == 200
                        async for line in s1.aiter_lines():
                            if line.startswith("event: stream_opened"):
                                s1_opened.set()

                hold_task = asyncio.create_task(_hold_stream_open())
                try:
                    await asyncio.wait_for(s1_opened.wait(), timeout=2.0)
                    await asyncio.wait_for(started.wait(), timeout=2.0)

                    # 第 1 个 SSE 流仍保持打开占位，第 2 个并发请求必须立刻被限流返回 429
                    r429 = await client.post(
                        "/api/v1/runs/stream",
                        json={"repo_path": str(repo), "task": "超限请求"},
                    )
                    assert r429.status_code == 429
                finally:
                    hold_task.cancel()
                    await asyncio.gather(hold_task, return_exceptions=True)

                # 客户端断开后，槽位应自动释放归零
                for _ in range(30):
                    health = (await client.get("/health")).json()
                    if health["active_runs"] == 0:
                        break
                    await asyncio.sleep(0.05)
                assert health["active_runs"] == 0

    asyncio.run(_run())


def test_standalone_benchmarks_endpoint(tmp_path: Path) -> None:
    """未配置浏览器身份验证的 v1 接口保留白名单基准列表。"""
    app = create_app(
        base_config=AgentConfig(trace_dir=tmp_path / "traces"),
        allowed_repo_roots=[Path("benchmarks")],
        db_path=tmp_path / "server.db",
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            bench_resp = await client.get("/api/v1/benchmarks")
            assert bench_resp.status_code == 200
            tasks = bench_resp.json()
            assert len(tasks) == 20
            required_keys = {"task_id", "title", "bug_type", "difficulty", "prompt", "repo_path"}
            for item in tasks:
                assert required_keys.issubset(item.keys())
                assert item["difficulty"] in {"easy", "medium", "hard"}
                assert item["repo_path"].startswith("benchmarks/task_")
                assert "\\" not in item["repo_path"]

            task_ids = [t["task_id"] for t in tasks]
            assert "task_01_rate_limiter" in task_ids
            assert "task_20_mini_spreadsheet" in task_ids

            health = (await client.get("/health")).json()
            assert health["status"] == "ok"
            assert health["default_provider"] in {"deepseek", "qwen"}

    asyncio.run(_run())


def test_benchmarks_endpoint_respects_allowed_repo_roots_whitelist(tmp_path: Path) -> None:
    """当白名单目录不含基准任务时，GET /api/v1/benchmarks 返回空列表，不越权暴露仓库 benchmarks/。"""
    empty_allowed = tmp_path / "empty_allowed"
    empty_allowed.mkdir()
    app = create_app(
        base_config=AgentConfig(trace_dir=tmp_path / "traces"),
        allowed_repo_roots=[empty_allowed],
        db_path=tmp_path / "server.db",
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/v1/benchmarks")
            assert resp.status_code == 200
            assert resp.json() == []

    asyncio.run(_run())

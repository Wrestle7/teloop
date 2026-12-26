"""T02。在真实模型客户端等待共享名额时，从 TCP 对端断开 v1 订阅。"""
import asyncio
from contextlib import aclosing
from pathlib import Path

import httpx
from httpx_sse import aconnect_sse

from agent_harness.config import AgentConfig
from agent_harness.loop import OpenAICompatibleLLMClient
from agent_harness.runtime.budget import ModelRequestPool
from agent_harness.sandbox.candidate import tree_hashes
from agent_harness.server import create_app
from agent_harness.server.storage import SQLiteRunStore
from agent_harness.trace import read_trace
from tests.test_checkpoint_v2 import TASK
from tests.test_v2_api import listen


async def waiting_client(job, pool):
    # 观察任务的暂停帧和信号量队列，避免用固定延时猜测请求进度或替换客户端工厂。
    async with asyncio.timeout(10):
        while not pool._slots._waiters:
            assert not job.done()
            await asyncio.sleep(0.01)
    assert len(pool._slots._waiters) == 1 and not pool._slots._waiters[0].done()
    session = job.get_stack(limit=1)[0].f_locals["session"]
    assert session.loop.request_pool is pool
    llm = session.loop.llm
    assert type(llm) is OpenAICompatibleLLMClient and not llm.config.has_api_key
    assert not llm._closed and llm._sdk is None
    return llm


async def test_v1_tcp_disconnect_while_waiting_for_model_slot(tmp_path: Path):
    cfg = AgentConfig(trace_dir=tmp_path / "traces", enable_memory=False, enable_lessons=False,
                      sandbox_mode="local").with_model("deepseek-flash")
    assert not cfg.has_api_key
    pool = ModelRequestPool(1)
    roots = []
    database = tmp_path / "runs.db"
    app = create_app(
        base_config=cfg, allowed_repo_roots=[TASK.repo_path], db_path=database,
        max_concurrent_runs=1, request_pool=pool, poll_interval_sec=0.01,
        llm_factory=OpenAICompatibleLLMClient, on_sandbox_created=roots.append,
    )
    original = tree_hashes(TASK.repo_path, source=True)
    runs = set()
    url = "/api/v1/runs/stream"
    request = {"repo_path": str(TASK.repo_path), "task": TASK.prompt}
    store = SQLiteRunStore(database)
    async with listen(app) as address, httpx.AsyncClient(base_url=address, trust_env=False, timeout=15) as http:
        # 两次断连期间始终占有唯一模型名额。第二次受理证明服务的运行名额确已归还。
        async with pool.slot():
            for index in range(2):
                async with (
                    aconnect_sse(http, "POST", url, json=request) as stream,
                    aclosing(stream.aiter_sse()) as events,
                ):
                    assert stream.response.status_code == 200
                    run = stream.response.headers["X-Run-Id"]
                    assert run not in runs
                    runs.add(run)
                    event = await anext(events)
                    assert event.event == "stream_opened" and event.json()["run_id"] == run
                    # 先读完模型调用意图，避免尚有未读帧时关闭 TCP 触发系统层连接重置。
                    async with asyncio.timeout(10):
                        while event.event != "llm_request":
                            event = await anext(events)
                    job = app.state.active_tasks[run]
                    llm = await waiting_client(job, pool)
                    assert len(roots) == index + 1 and tree_hashes(roots[index]) == original
                    assert (await store.get_run(run)).status == "running"
                    assert pool.active == 1 and len(app.state.active_tasks) == 1
                    async with http.stream("POST", url, json=request) as competing:
                        assert competing.status_code == 429
                        await competing.aread()
                    assert app.state.active_tasks[run] is job and not job.done()
                # 只关闭对端连接。wait 超时也不会主动取消服务端任务。
                done, _ = await asyncio.wait({job}, timeout=10)
                assert job in done and job.cancelled() and not app.state.active_tasks
                assert llm._closed and llm._sdk is None and not roots[index].parent.exists()
                assert pool.active == 1 and not pool._slots._waiters
                record = await store.get_run(run)
                assert record.status == "cancelled" and record.stop_reason == "client_disconnected"
                assert record.finished_at and record.steps_used == record.total_tokens == record.cost_usd == 0
                trace = read_trace(cfg.trace_dir / f"{run}.jsonl")
                assert any(e.event_type == "run_started" and e.run_id == run for e in trace)
                assert not any(e.event_type.startswith("request_") or e.event_type == "llm_response" for e in trace)
                assert trace[-1].event_type == "run_cancelled"
                budget = trace[-1].payload["budget"]
                assert budget["physical_requests_complete"]
                assert budget["physical_requests"] == budget["unknown_requests"] == budget["reserved_cost_usd"] == 0
        assert pool.active == 0 and pool.peak == 1
        assert {r.run_id for r in await store.list_runs()} == runs
    assert tree_hashes(TASK.repo_path, source=True) == original

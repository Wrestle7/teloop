"""同一批真实工具事件的断线恢复对照。额外传输协议仅挂载在本次回环实验服务。"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from hashlib import sha256
from importlib.metadata import version
from itertools import permutations
import json
import os
from pathlib import Path
import platform
from statistics import median
import tempfile
from time import perf_counter_ns

from fastapi import Request, WebSocket, WebSocketDisconnect
from httpx_sse import aconnect_sse
from websockets.asyncio.client import connect

from agent_harness.server.managed_store import ACTIVE
from tests.test_v2_api import cli, dirty_repo, listen, local_app, read_workload


def comparison_endpoints(app):
    store = app.state.run_store

    @app.get("/api/v2/measure/{run_id}/poll")
    async def poll(request: Request, run_id: str, after: int = 0):
        owner = request.state.actor.owner_id
        deadline = asyncio.get_running_loop().time() + 1.0
        while True:
            page = await store.events(owner, run_id, after=after)
            if page or asyncio.get_running_loop().time() >= deadline:
                return page
            if (await store.get_attempt(owner, run_id))["status"] not in ACTIVE:
                return []
            await asyncio.sleep(.02)

    @app.websocket("/measure/{run_id}/ws")
    async def websocket(socket: WebSocket, run_id: str):
        if socket.client.host != "127.0.0.1" or "origin" in socket.headers:
            await socket.close()
            return
        actor = app.state.access.authenticate_cli(socket.headers.get("authorization", ""))
        await socket.accept()
        try:
            cursor = int(await socket.receive_text())
            while True:
                page = await store.events(actor.owner_id, run_id, after=cursor)
                if not page:
                    if (await store.get_attempt(actor.owner_id, run_id))["status"] in ACTIVE:
                        try:
                            message = await asyncio.wait_for(socket.receive(), timeout=.02)
                        except TimeoutError:
                            continue
                        if message["type"] != "websocket.disconnect":
                            await socket.close(code=1008)
                        return
                    await socket.close()
                    return
                for event in page:
                    await socket.send_json(event)
                    cursor = event["seq"]
        except WebSocketDisconnect:
            # 消费方在指定序号关闭连接，再从最后一次已确认的序号继续。
            return


def canonical(events):
    return json.dumps(events, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf8")


async def live(folder: Path):
    """三名订阅者同时接收受理、空窗之后的工具调用、终态，观察长轮询的续订次数。"""
    repo = dirty_repo(folder / "repo")
    app = local_app(folder, repo)
    comparison_endpoints(app)
    modes = ("poll", "sse", "websocket")
    opened = dict.fromkeys(modes, 0)
    idle = dict.fromkeys(modes, 0)
    ready = {name: asyncio.Event() for name in modes}
    seen = {name: asyncio.Event() for name in modes}

    async def listen_to(mode):
        data = []

        def add(event):
            data.append(event)
            ready[mode].set()
            if event["event_type"] == "tool_result":
                seen[mode].set()

        opened[mode] += 1
        if mode == "sse":
            async with aconnect_sse(client, "GET", f"runs/{run_id}/events") as source:
                source.response.raise_for_status()
                async for item in source.aiter_sse():
                    add(item.json())
        elif mode == "websocket":
            url = address.replace("http://", "ws://") + f"/measure/{run_id}/ws"
            async with connect(url, additional_headers={"authorization": client.headers["authorization"]},
                               proxy=None, compression=None) as sock:
                await sock.send("0")
                async for message in sock:
                    add(json.loads(message))
        else:
            while True:
                result = await client.get(f"measure/{run_id}/poll", params={"after": len(data)})
                page = result.raise_for_status().json()
                if not page:
                    idle[mode] += 1
                for item in page:
                    add(item)
                if data and data[-1]["event_type"] == "run_terminal":
                    break
                opened[mode] += 1
        return data

    async with listen(app, ws="websockets") as address, cli(app, address) as client:
        async with asyncio.timeout(20), asyncio.TaskGroup() as group:
            async with read_workload(app, repo) as (run_id, read_files):
                jobs = [group.create_task(listen_to(mode)) for mode in modes]
                await asyncio.gather(*(event.wait() for event in ready.values()))
                await asyncio.sleep(1.25)
                await read_files(1)
                await asyncio.gather(*(event.wait() for event in seen.values()))
        actual = await app.state.run_store.events(app.state.access.owner_id, run_id)
        if not all(job.result() == actual for job in jobs):
            raise RuntimeError("在线订阅内容不一致")
        return {"events": len(actual), "openings": opened, "empty_responses": idle, "idle_seconds": 1.25}


async def transfer(client, address: str, run_id: str, mode: str, count: int, expected: bytes):
    # 256 条是同一 SQLite 查询的单页上限，两个断开点均位于完整页的末尾。
    received, first_ms = [], []
    opened = 0
    started = perf_counter_ns()
    for final in (256, 512, count):
        begin = perf_counter_ns()
        after = len(received)

        def consume(event):
            if len(received) == after:
                first_ms.append((perf_counter_ns() - begin) / 1e6)
            if event["seq"] != len(received) + 1:
                raise RuntimeError("事件断序或重复")
            received.append(event)

        if mode == "sse":
            opened += 1
            headers = {"Last-Event-ID": str(after)} if after else {}
            async with aconnect_sse(client, "GET", f"runs/{run_id}/events", headers=headers) as stream:
                stream.response.raise_for_status()
                async for item in stream.aiter_sse():
                    consume(item.json())
                    if len(received) == final:
                        break
        elif mode == "websocket":
            opened += 1
            url = address.replace("http://", "ws://") + f"/measure/{run_id}/ws"
            async with connect(url, additional_headers={"authorization": client.headers["authorization"]},
                               proxy=None, compression=None) as sock:
                await sock.send(str(after))
                async for raw in sock:
                    consume(json.loads(raw))
                    if len(received) == final:
                        break
        else:
            while len(received) < final:
                opened += 1
                result = await client.get(f"measure/{run_id}/poll", params={"after": len(received)})
                events = result.raise_for_status().json()
                if not events:
                    raise RuntimeError("轮询缺少已登记事件")
                for event in events:
                    consume(event)
        if len(received) != final:
            raise RuntimeError("重连断点不一致")
    elapsed = (perf_counter_ns() - started) / 1e6
    if canonical(received) != expected:
        raise RuntimeError("回放结果不一致")
    return {"openings": opened, "elapsed_ms": elapsed, "first_after_reconnect_ms": median(first_ms[1:])}


async def measure(folder: Path, rounds: int):
    repo = dirty_repo(folder / "repo")
    app = local_app(folder, repo)
    comparison_endpoints(app)
    async with listen(app, ws="websockets") as address, cli(app, address) as client:
        async with read_workload(app, repo) as (run_id, read_files):
            await read_files(265)
        events = []
        while page := await app.state.run_store.events(app.state.access.owner_id, run_id, after=len(events)):
            events.extend(page)
        if len(events) <= 512:
            raise RuntimeError("实际事件不足以跨页重连")
        expected = canonical(events)
        results = defaultdict(list)
        for _ in range(rounds):
            for order in permutations(("sse", "poll", "websocket")):
                for mode in order:
                    results[mode].append(await transfer(client, address, run_id, mode, len(events), expected))
    return {
        "live": await live(folder / "online"),
        "versions": {"python": platform.python_version(), **{
            name: version(name) for name in ("httpx", "httpx-sse", "uvicorn", "websockets", "fastapi")}},
        "events": len(events), "canonical_bytes": len(expected), "canonical_sha256": sha256(expected).hexdigest(),
        "measurements_per_transport": 6 * rounds,
        "median": {mode: {key: round(median(record[key] for record in records), 3) for key in records[0]}
                   for mode, records in results.items()},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, default=Path(".tmp_sandbox/compare-streams"))
    parser.add_argument("--rounds", type=int, default=1, choices=range(1, 21))
    args = parser.parse_args()
    root = args.workspace.resolve()
    root.mkdir(parents=True, exist_ok=True)
    for name in ("TMP", "TEMP", "TMPDIR"):
        os.environ[name] = str(root)
    tempfile.tempdir = str(root)
    # 整个实验共用同一 TCP 事件循环。显式断开仍在传输的连接时，Windows
    # Proactor 的异步关闭回调可能收到连接重置，Selector 可直接等待套接字事件。
    with tempfile.TemporaryDirectory(dir=root) as directory, asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        result = runner.run(measure(Path(directory), args.rounds))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

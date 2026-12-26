"""用同一组已持久化的真实工具结果比较 SSE、分页增量和状态查询。"""
from __future__ import annotations

import asyncio
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import tempfile
from threading import Event
from time import perf_counter

from agent_harness.managed_client import ManagedClient
from tests.test_delivery_recovery import BASE, ROOT
from tests.test_v2_api import listen, local_app, read_workload


def fetch(client: ManagedClient, run_id: str, mode: str, after: int) -> tuple[dict, list]:
    responses = []
    hooks = client.http.event_hooks["response"]
    hooks.append(responses.append)
    events = []
    start = perf_counter()
    try:
        if mode == "sse":
            events = list(client.watch(run_id, after=after))
            last = events[-1]["seq"]
        elif mode == "page":
            cursor = after
            while True:
                page = client.page(run_id, cursor, 100)
                events.extend(page["events"])
                last = page["last_seq"]
                cursor = events[-1]["seq"]
                if cursor == last:
                    break
        else:
            detail = client.detail(run_id)
            assert len(detail["attempts"]) == 1 and detail["status"] == "finished"
            last = detail["last_seq"]
        elapsed = perf_counter() - start
    finally:
        hooks.remove(responses.append)
    return dict(ms=elapsed * 1000, requests=len(responses), events=len(events),
                bytes=sum(r.num_bytes_downloaded for r in responses), last_seq=last), events


async def compare(root: Path) -> dict:
    repo = shutil.copytree(BASE, root / "中文 仓库")
    app = local_app(root, repo)
    async with listen(app) as address:
        credential = app.state.access.credential_path
        with (ManagedClient(address, credential) as stream, ManagedClient(address, credential) as pages,
              ManagedClient(address, credential) as status):
            async with read_workload(app, repo) as (run_id, read_files):
                first, = await asyncio.to_thread(lambda: list(stream.watch(run_id, limit=1)))
                cursor = first["seq"]
                assert cursor == 1 and first["event_type"] == "run_accepted"
                connected, idle = Event(), {"sse": 0, "page": 0, "status": 0}

                def opened(_):
                    idle["sse"] += 1
                    connected.set()

                stream.http.event_hooks["response"].append(opened)
                async with asyncio.TaskGroup() as group:
                    waiting = group.create_task(asyncio.to_thread(lambda: list(stream.watch(run_id, cursor, limit=1))))
                    assert await asyncio.to_thread(connected.wait, 10)
                    started = perf_counter()
                    for _ in range(12):
                        page, detail = await asyncio.gather(
                            asyncio.to_thread(pages.page, run_id, cursor), asyncio.to_thread(status.detail, run_id),
                        )
                        assert page["events"] == [] and detail["last_seq"] == cursor
                        idle["page"] += 1
                        idle["status"] += 1
                        await asyncio.sleep(.2)
                    idle["seconds"] = perf_counter() - started
                    assert not waiting.done()
                    await read_files(265)
                next_event, = waiting.result()
                assert next_event["seq"] == cursor + 1
                stream.http.event_hooks["response"].remove(opened)
            assert (await asyncio.to_thread(status.detail, run_id))["last_seq"] > 512
            reference, rows = [], []
            clients = {"sse": stream, "page": pages, "status": status}
            for index in range(7):
                order = list(clients)
                offset = index % len(order)
                row = {}
                for mode in order[offset:] + order[:offset]:
                    reading, events = await asyncio.to_thread(fetch, clients[mode], run_id, mode, cursor)
                    if mode != "status":
                        assert [e["seq"] for e in events] == list(range(cursor + 1, reading["last_seq"] + 1))
                        reference = reference or events
                        assert events == reference
                    row[mode] = reading
                assert len({metrics["last_seq"] for metrics in row.values()}) == 1
                if index:
                    rows.append(row)
            return dict(
                python=platform.python_version(), platform=platform.system(), httpx=version("httpx"),
                httpx_sse=version("httpx-sse"), idle=idle, warmup=1, rounds=len(rows),
                events_sha256=sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest(),
                medians={key: {k: median(r[key][k] for r in rows) for k in rows[0][key]} for key in clients},
                rows=rows,
            )


if __name__ == "__main__":
    folder = ROOT / ".tmp_sandbox" / "upgrade" / "a7"
    folder.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=folder) as work:
        os.environ.update(TEMP=work, TMP=work, TMPDIR=work)
        tempfile.tempdir = work
        report = asyncio.run(compare(Path(work)))
    (folder / "client-results.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))

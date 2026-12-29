"""在独立本机服务和 Chrome 上验收对话页的后台任务面板，不发送模型请求或采集图像。"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import sqlite3
from statistics import median
import tempfile
from urllib.parse import urlsplit

from playwright.async_api import Page, async_playwright

from agent_harness.config import AgentConfig
from agent_harness.loop.llm import OpenAICompatibleLLMClient
from agent_harness.runtime.budget import ModelRequestPool
from agent_harness.schemas import StopReason
from agent_harness.server import create_app
from tests.test_managed_service import TASK as INI_TASK, accept, await_approval, checkpoint_at
from tests.test_v2_api import TASK, dirty_repo, listen, read_workload, unregistered


ROOT = Path(__file__).resolve().parents[1]


async def visible(page: Page, selector: str) -> None:
    await page.locator(selector).wait_for(state="visible")


async def ready(page: Page) -> None:
    await page.wait_for_function("""() => document.getElementById('connection').classList.contains('good')""")


async def selected(page: Page, run: str) -> None:
    await page.wait_for_function("""id => document.getElementById('managed-attempt').value === id &&
      document.getElementById('connection').classList.contains('good')""", arg=run)


async def cursor(page: Page, seq: int) -> None:
    await page.wait_for_function("""n => Number(document.getElementById('managed-events').dataset.cursor) >= n""",
                                 arg=seq)


async def task_list(page: Page) -> None:
    if not await page.locator("#task-panel").is_visible():
        await page.locator("#tasks").click()
    if await page.locator("#toggle-list").is_visible():
        await page.locator("#toggle-list").click()
    await page.locator("#new-managed:enabled").wait_for()


async def logout(page: Page) -> None:
    if await page.locator("#task-panel").is_visible():
        await page.locator("#close-tasks").click()
    await page.locator("#context").click()
    await page.locator("#logout").click()
    await visible(page, "#pair-code")


async def choose(page: Page, uid: str) -> None:
    await task_list(page)
    await page.locator("#refresh-list").click()
    await page.locator(f'#managed-runs button[data-run-id="{uid}"]').click()
    await selected(page, uid)


def projected_history(source: Path, directory: Path) -> list[dict]:
    """只在独立副本上查询已投影的事件列。原服务需已停止，拒绝漏读 WAL。"""
    wal = source.with_name(source.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("请使用已经完整关闭并检查点落盘的只读历史副本")
    data = shutil.copyfile(source, directory / "archive.db")
    db = sqlite3.connect(data.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT run_id,seq,event_type,step,timestamp,source,payload_json FROM run_events
            WHERE run_id=(SELECT run_id FROM run_events GROUP BY run_id ORDER BY COUNT(*) DESC,run_id LIMIT 1)
            ORDER BY seq LIMIT 640
        """)
        events = []
        for row in rows:
            event = dict(row)
            event["payload"] = json.loads(event.pop("payload_json"))
            events.append(event)
        return events
    finally:
        db.close()


async def compare_dom(page: Page, events: list[dict]) -> dict:
    # 每个方案复用相同的行格式、输入和最终行数。包含浏览器同步布局，不计网络请求和页面下载。
    assert len(events) >= 128
    records = events[:128]
    assert [e["seq"] for e in records] == list(range(records[0]["seq"], records[0]["seq"] + len(records)))
    measurements = await page.evaluate("""async events => {
      const {eventRow} = await import('/static/timeline.js');
      const results = {redraw: [], append: [], batch: []};
      let expected;
      const target = document.getElementById('managed-events');
      const bench = target.cloneNode(false);
      target.replaceWith(bench);
      try {
        for (const order of [['redraw','append','batch'], ['batch','redraw','append'], ['append','batch','redraw']]) {
          for (const key of order) {
            bench.replaceChildren();
            const size = key === 'batch' ? 32 : 1;
            const start = performance.now();
            for (let i=0; i<events.length; i+=size) {
              if (key==='redraw') bench.replaceChildren(...events.slice(0,i+1).map(eventRow));
              else {
                const fragment = document.createDocumentFragment();
                for (const item of events.slice(i,i+size)) fragment.append(eventRow(item));
                bench.append(fragment);
              }
              bench.scrollTop = bench.scrollHeight;
            }
            results[key].push(performance.now()-start);
            const visible = [...bench.children].map(item => [item.dataset.seq,item.textContent]);
            const text = JSON.stringify(visible);
            if (!expected) expected=text;
            if (text !== expected || visible.length !== events.length) throw new Error('不同更新方式最后展示内容不一致');
          }
        }
      } finally {
        bench.replaceWith(target);
      }
      return results;
    }""", records)
    return {"total": len(events), "compared": len(records), "rounds": 3,
            "median_ms": {name: round(median(values), 2) for name, values in measurements.items()}}


async def stream(app, page: Page, repo: Path, posts: Counter) -> dict:
    store, owner = app.state.run_store, app.state.access.owner_id
    original_posts = posts.copy()
    async with read_workload(app, repo) as (uid, read):
        await choose(page, uid)
        await page.locator("#activity-panel > summary").click()
        await read(22)
        state = await store.detail(owner, uid)
        await cursor(page, state["last_seq"])
        timeline = page.locator("#managed-events")
        assert state["last_seq"] > 22
        await page.locator("#event-filter").focus()
        top = await timeline.evaluate("item => (item.scrollTop = 42, item.scrollTop)")
        assert top > 0
        await read(6)
        await cursor(page, (await store.detail(owner, uid))["last_seq"])
        assert await timeline.evaluate("item => item.scrollTop") == top
        assert await page.evaluate("() => document.activeElement.id") == "event-filter"
        await visible(page, "#jump-events")
        await page.locator("#jump-events").click()
        await page.context.set_offline(True)
        await page.wait_for_function("() => document.getElementById('connection').classList.contains('warn')")
        before = int(await timeline.get_attribute("data-cursor"))
        await read(265)
        after = (await store.detail(owner, uid))["last_seq"]
        assert after - before > 512
        await page.context.set_offline(False)
        await cursor(page, after)
        await ready(page)
        seqs = await timeline.locator("li").evaluate_all("rows => rows.map(row => Number(row.dataset.seq))")
        assert seqs == list(range(max(1, after - 639), after + 1))
        assert not await overflow(page)
        await page.locator("#event-filter").select_option("request")
        assert await timeline.locator("li").count() == 0
        await page.locator("#event-filter").select_option("tool")
        assert await timeline.locator("li").count() > 0
        await page.locator("#event-filter").select_option("all")
        assert len(seqs) == await timeline.locator("li").count()
    final = await store.detail(owner, uid)
    await cursor(page, final["last_seq"])
    await page.wait_for_function("() => document.getElementById('run-status').textContent === '已结束'")
    events = await store.events(owner, uid, limit=512)
    events.extend(await store.events(owner, uid, after=events[-1]["seq"], limit=512))
    assert len(events) == final["last_seq"] and original_posts == posts
    stats = await compare_dom(page, events)
    await page.set_viewport_size({"width": 320, "height": 680})
    assert not (bad := await overflow(page)), bad
    await page.locator("#toggle-list").focus()
    await page.keyboard.press("Enter")
    await visible(page, "#new-managed")
    assert await page.evaluate("() => document.activeElement.id") == "run-search"
    await page.locator("#new-managed").focus()
    await page.keyboard.press("Enter")
    await visible(page, "#new-dialog")
    assert not (bad := await overflow(page)), bad
    await page.keyboard.press("Escape")
    await page.locator("#new-dialog").wait_for(state="hidden")
    await page.keyboard.press("Escape")
    await page.locator("#task-panel").wait_for(state="hidden")
    await page.set_viewport_size({"width": 1440, "height": 900})
    await choose(page, uid)
    await page.locator("#activity-panel > summary").click()
    floor = final["last_seq"] - 100
    await store.trim_events(owner, uid, through=floor)
    await page.locator("#refresh-run").click()
    await page.wait_for_function("n => document.getElementById('timeline-note').textContent.includes(n)", arg=str(floor))
    await ready(page)
    assert await page.locator("#managed-events li").first.get_attribute("data-seq") == str(floor + 1)
    return {"disconnected_events": after - before, "posts": 0, "live_tools": stats, "trimmed": floor}


async def overflow(page: Page) -> list[str]:
    return await page.evaluate("""() => [...document.querySelectorAll(
      'body,#run-space,.topbar,#run-drawer,.panel,dialog,.page,#managed-events')]
      .filter(item => item.clientWidth && item.scrollWidth > item.clientWidth + 1)
      .map(item => item.id || item.className || item.tagName)""")


async def pair(app, page: Page, address: str) -> None:
    await page.goto(address)
    await visible(page, "#pair-code")
    code = await app.state.access.issue_pairing()
    await page.locator("#pair-code").fill(code)
    await page.keyboard.press("Enter")
    await task_list(page)
    assert not await page.locator("#pair-code").input_value()
    assert not await page.evaluate("""secret => location.href.includes(secret) ||
      document.documentElement.outerHTML.includes(secret) || document.cookie ||
      localStorage.length || Object.keys(sessionStorage).some(k => !['conversation','mode'].includes(k) ||
      sessionStorage.getItem(k).includes(secret))""", code)


async def create_cancel(app, page: Page, posts: Counter) -> dict:
    await page.locator("#new-managed").click()
    await visible(page, "#managed-create")
    assert not await overflow(page)
    await page.locator("#managed-repo").select_option("limiter")
    await page.locator("#task-model > summary").click()
    assert "旧版预设单价" in await page.locator("#model-note").inner_text()
    await page.locator("#managed-model").select_option("deepseek-v4-pro")
    assert "官方峰值单价" in await page.locator("#model-note").inner_text()
    team = page.locator('#managed-explore option[value="explore_team"]')
    assert await team.is_disabled() and await page.locator("#managed-review").is_disabled()
    assert "剩余费用不足" in await team.text_content()
    await page.locator("#managed-model").select_option("deepseek-v4-flash")
    assert await team.is_enabled() and await page.locator("#managed-review").is_enabled()
    await page.locator("#task-tools > summary").click()
    assert "尚未探测" in await page.locator("#mcp-options").inner_text()
    await page.locator("#probe-tools").click()
    await page.wait_for_function("() => document.getElementById('mcp-options').textContent.includes('探测成功')")
    await page.locator("#mcp-builtin").check()
    await page.locator("#managed-task").fill(TASK)
    await page.locator("#managed-steps").fill("9")
    await page.locator("#task-checks > summary").click()
    await page.locator("#managed-explore").select_option("explore_team")
    await page.locator("#managed-review").check()
    await page.locator("#managed-create").click()
    await page.wait_for_function("""() => !document.querySelector('#create-error').hidden ||
      !!document.querySelector('#managed-nodes [data-node="main"]') || document.querySelector('#run-status').classList.contains('bad')""")
    assert not await page.locator("#create-error").is_visible(), await page.locator("#create-error").inner_text()
    await page.locator("#nodes-panel > summary").click()
    await visible(page, '#managed-nodes [data-node="main"]')
    uid = await page.locator("#managed-attempt").input_value()
    owner = app.state.access.owner_id
    result = await app.state.run_store.detail(owner, uid)
    nodes = {node["node_id"]: node for node in result["nodes"]}
    assert nodes["main"]["depends_on"] == ["join"]
    assert nodes["join"]["depends_on"] == ["explore_a", "explore_b"]
    assert nodes["explore_a"]["reason"] == "step_limit"
    assert result["effective"]["model"] == "deepseek-v4-flash"
    assert result["effective"]["price_source"] == "official_peak"
    builtin, = result["mcp_servers"]
    assert set(builtin["loaded"]) == {"read_file", "grep"} and not builtin["called"]
    await page.locator("#tools-panel > summary").click()
    assert "实际调用" in await page.locator("#runtime-tools").inner_text()
    assert not any(row["sent"] for row in result["usage"])
    assert not await overflow(page)
    await page.reload()
    await choose(page, uid)
    assert posts["/api/v2/runs"] == 1
    assert TASK not in await page.locator("body").inner_text()
    service = app.state.managed_service
    await service.shutdown()
    await service.start()
    await visible(page, "#resume-managed")
    await ready(page)
    async with page.expect_response(lambda r: r.url.endswith("/resume")) as submission:
        await page.locator("#resume-managed").click()
    response = await submission.value
    assert response.status == 202
    child = (await response.json())["run_id"]
    await selected(page, child)
    assert await page.locator("#managed-runs button").count() == 1
    await page.locator("#managed-attempt").select_option(uid)
    await selected(page, uid)
    assert not await page.locator("#run-actions button").count()
    await page.locator("#show-latest").click()
    await selected(page, child)
    uid = child
    await page.locator("#cancel-managed").click()
    await visible(page, "#confirm-dialog")
    assert await page.evaluate("() => document.activeElement.id") == "decline"
    await page.keyboard.press("Escape")
    assert posts[f"/api/v2/runs/{uid}/cancel"] == 0
    await page.locator("#cancel-managed").click()
    await page.locator("#accept-confirm").click()
    await page.wait_for_function("() => document.getElementById('run-status').textContent === '已取消'")
    result = await app.state.run_store.detail(owner, uid)
    assert result["status"] == "cancelled" and not any(row["sent"] for row in result["usage"])
    assert len(result["attempts"]) == 2
    return {"create_posts": posts["/api/v2/runs"], "attempts": len(result["attempts"]), "nodes": sorted(nodes),
            "sent": 0, "status": result["status"], "mcp_loaded": sorted(builtin["loaded"])}


async def deliver(app, page: Page, address: str, repo: Path, posts: Counter) -> dict:
    """发布之后、登记之前的真实终态。重验补丁、无效许可和两次预演的排他性。"""
    index = (repo / ".git/index").read_bytes()
    state, receipt = await unregistered(app, repo)
    changes = state.delivery.changes()
    published = {path: (path.stat().st_mtime_ns, sha256(path.read_bytes()).hexdigest())
                 for path in (receipt.patch, receipt.manifest)}
    await choose(page, state.run_id)
    item = page.locator(f'#managed-runs button[data-run-id="{state.run_id}"]')
    assert "可补交付" in await item.inner_text()
    await page.locator("#finalize-managed").click()
    await page.locator("#delivery-panel > summary").click()
    await visible(page, "#managed-preview")
    assert not await page.locator("#finalize-managed").count()
    assert "有补丁" in await item.inner_text()
    await task_list(page)
    await page.locator('[data-filter="patch"]').click()
    assert await page.locator("#managed-runs button").count() == 1
    await page.locator('[data-filter="all"]').click()
    await choose(page, state.run_id)
    await page.locator("#delivery-panel > summary").click()
    assert all((path.stat().st_mtime_ns, sha256(path.read_bytes()).hexdigest()) == original
               for path, original in published.items())
    assert await page.locator("#artifact-controls a[download]").count() == 2
    async with page.expect_download() as download:
        await page.locator("#artifact-controls a[download]", has_text="下载补丁").click()
    actual = await (await download.value).path()
    assert actual.read_bytes() == receipt.patch.read_bytes()
    await page.locator("#view-patch").click()
    await visible(page, "#patch-content")
    assert await page.locator("#patch-content").text_content() == receipt.patch.read_bytes().decode()
    await page.locator("#view-patch").click()
    assert not await page.locator("#patch-content").text_content()
    await page.locator("#managed-preview").click()
    await visible(page, "#write-grant")
    assert await page.locator("#managed-apply").is_disabled()
    assert not await page.evaluate("""() => Object.keys(sessionStorage).some(k =>
      !['conversation','mode'].includes(k)) || localStorage.length || document.cookie""")
    await page.reload()
    await choose(page, state.run_id)
    await page.locator("#delivery-panel > summary").click()
    assert not await page.locator("#write-grant").is_visible()
    await page.locator("#managed-preview").click()
    await visible(page, "#write-grant")
    await page.locator("#confirm-apply").check()
    await page.locator("#write-grant").wait_for(state="hidden")
    assert await page.locator("#managed-apply").is_disabled()
    assert "过期" in await page.locator("#artifact-error").inner_text()
    second = await page.context.new_page()
    await second.goto(address)
    await choose(second, state.run_id)
    await second.locator("#delivery-panel > summary").click()
    await page.locator("#managed-preview").click()
    await visible(page, "#write-grant")
    await page.locator("#confirm-apply").check()
    await second.locator("#managed-preview").click()
    await visible(second, "#write-grant")
    async with page.expect_response(lambda r: r.url.endswith("/apply")) as rejected:
        await page.locator("#managed-apply").click()
    assert (await rejected.value).status == 409
    assert all((repo / name).read_bytes() == before if before is not None else not (repo / name).exists()
               for name, (before, _) in changes.items())
    await second.locator("#confirm-apply").check()
    async with second.expect_response(lambda r: r.url.endswith("/apply")) as applied:
        await second.locator("#managed-apply").click()
    assert (await applied.value).status == 200 and (await (await applied.value).json())["written"]
    assert all((repo / name).read_bytes() == after for name, (_, after) in changes.items())
    assert (repo / ".git/index").read_bytes() == index
    assert posts[f"/api/v2/runs/{state.run_id}/apply"] == 2
    await second.close()
    await page.locator("#refresh-run").click()
    await page.wait_for_function("() => document.getElementById('managed-changes').textContent.includes('已写回')")
    await page.locator("#managed-preview").click()
    await visible(page, "#preview-result")
    assert not await page.locator("#write-grant").is_visible()
    assert "一致" in await page.locator("#preview-result").inner_text()
    return {"finalize": len(published), "files": len(changes), "index_unchanged": True,
            "expired_disabled": True, "stale": 409, "applied": 200, "after": True}


async def approvals(app, page: Page, address: str, posts: Counter) -> dict:
    """从未修复的上游 INI 题真实发起独立公开验收，禁止将未授权当作断言失败。"""
    service, owner = app.state.managed_service, app.state.access.owner_id
    store = service.store
    results = {}
    for mode in ("expire", "deny", "approve"):
        row = await accept(service, owner)
        uid = row["run_id"]
        await choose(page, uid)
        other = None
        if mode == "approve":
            other = await page.context.new_page()
            await other.goto(address)
            await choose(other, uid)
        async with checkpoint_at(service, row, timeout=2 if mode == "expire" else 20) as (_, control, save):
            async with asyncio.TaskGroup() as group:
                public = group.create_task(control.submit(1))
                aid, _ = await await_approval(store, owner, uid)
                await visible(page, "#approve")
                await ready(page)
                await task_list(page)
                await page.locator('[data-filter="action"]').click()
                assert "请审批" in await page.locator(f'#managed-runs button[data-run-id="{uid}"]').inner_text()
                await page.locator('[data-filter="all"]').click()
                await choose(page, uid)
                route = f"/api/v2/runs/{uid}/approvals/{aid}/decision"
                if mode == "approve":
                    await visible(other, "#approve")
                    await ready(other)
                    async with page.expect_response(lambda response: response.url.endswith(route)) as first:
                        async with other.expect_response(lambda response: response.url.endswith(route)) as second:
                            await asyncio.gather(*(tab.locator("#approve").evaluate("button => button.click()")
                                                   for tab in (page, other)))
                    assert sorted([(await first.value).status, (await second.value).status]) == [200, 409]
                elif mode == "deny":
                    await page.locator("#deny-managed").click()
            result = public.result()
            assert not result.passed and bool(result.attempts) == (mode == "approve")
            assert posts[route] == {"approve": 2, "deny": 1, "expire": 0}[mode]
            save(stop=StopReason.VERIFIER_FAILED.value)
        if other:
            await other.close()
        await service.shutdown()
        await service.start()
        detail = await store.detail(owner, uid)
        assert detail["status"] == "finished"
        assert detail["verification"]["public"] == ("failed" if mode == "approve" else "denied")
        await page.locator("#refresh-run").click()
        await page.wait_for_function("() => document.getElementById('run-status').textContent === '已结束'")
        await ready(page)
        assert not await page.locator("#approve").count()
        assert len(detail["approvals"]) == 1
        result_text = await page.locator(f'#managed-runs button[data-run-id="{uid}"]').inner_text()
        assert ("公开验收 · 失败" if mode == "approve" else "公开验收 · 已拒绝") in result_text
        assert INI_TASK.prompt not in result_text
        results[mode] = {"attempts": result.attempts, "public": detail["verification"]["public"]}
        if mode != "approve":
            assert not await page.locator("#extract-lesson").count()
    await task_list(page)
    await page.locator('[data-filter="failed"]').click()
    assert await page.locator("#managed-runs button").count() == 1
    await page.locator('[data-filter="all"]').click()
    await page.locator("#run-search").fill(INI_TASK.task_id)
    assert await page.locator("#managed-runs button").count() == 3
    await page.set_viewport_size({"width": 320, "height": 680})
    await visible(page, "#managed-runs")
    assert not (bad := await overflow(page)), bad
    await page.keyboard.press("Escape")
    await page.locator("#task-panel").wait_for(state="hidden")
    await page.set_viewport_size({"width": 1440, "height": 900})
    await task_list(page)
    await page.locator("#run-search").fill("")
    await choose(page, uid)
    await page.locator("#tools-panel > summary").click()
    await page.locator("#extract-lesson").click()
    await visible(page, '[data-review="approve"]')
    await page.locator('[data-review="approve"]').click()
    await visible(page, '[data-review="disable"]')
    await page.locator('[data-review="disable"]').click()
    await page.wait_for_function("() => document.getElementById('lesson-list').textContent.includes('已停用')")
    assert not await page.locator("#lesson-list [data-review]").count()
    await page.keyboard.press("Escape")
    return {"approval": results, "race": [200, 409], "lesson": "deprecated"}


async def historical_limits(page: Page, source: Path) -> None:
    """只读旧投影。核对真实请求次数保护和未附细分原因的旧停止事件。"""
    path = source.resolve(strict=True)
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("旧库必须已停止服务且无待合并 WAL")
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT run_id, seq, event_type, step, timestamp, source, payload_json
            FROM run_events WHERE event_type IN ('guardrail_triggered','run_finished') ORDER BY rowid
        """)
        events = []
        for row in rows:
            item = dict(row)
            payload = json.loads(item.pop("payload_json"))
            if (payload.get("reason") == "request_limit" or
                    payload.get("stop_reason") == "max_cost" and not payload.get("limit_reason")):
                item["payload"] = {key: payload[key] for key in ("reason", "stop_reason", "limit_reason") if key in payload}
                events.append(item)
    finally:
        db.close()
    assert any(item["event_type"] == "guardrail_triggered" for item in events)
    assert any(item["event_type"] == "run_finished" for item in events)
    labels = await page.evaluate("""async items => {
        const {eventRow} = await import('/static/timeline.js');
        return items.map(item => eventRow(item).textContent);
    }""", events)
    for item, text in zip(events, labels, strict=True):
        expected = "剩余物理请求次数不足" if item["event_type"] == "guardrail_triggered" else "预算限制（具体类别未记录）"
        assert expected in text and "已达费用上限" not in text
    print(json.dumps({"legacy_limits": len(events)}), flush=True)


async def preflight_limits(page: Page, directory: Path, repo: Path) -> None:
    """真实请求在出站前触发两类保护。两次均应有费用余额，没有任何已发送请求。"""
    for expected, bound, cost, text in (
        ("cost_limit", 32768, .0001, "剩余费用不足以预留下一次请求"),
        ("input_too_large", 1, 1, "单次请求输入超过上限"),
    ):
        folder = directory / expected
        config = AgentConfig(trace_dir=folder / "traces", enable_memory=False, max_cost_usd=cost,
                             input_token_upper_bound=bound, max_output_tokens=1024)
        assert not config.has_api_key
        app = create_app(base_config=config, registered_repos={"ini": repo}, allowed_repo_roots=[repo],
                         db_path=folder / "state.db", llm_factory=OpenAICompatibleLLMClient,
                         poll_interval_sec=.03, heartbeat_interval_sec=.2)
        async with listen(app) as address:
            await pair(app, page, address)
            await page.locator("#new-managed").click()
            await page.locator("#managed-task").fill(INI_TASK.prompt)
            await page.locator("#managed-create").click()
            await page.wait_for_function("() => document.getElementById('run-status').textContent === '已结束'")
            await ready(page)
            uid = await page.locator("#managed-attempt").input_value()
            run = await app.state.run_store.detail(app.state.access.owner_id, uid)
            assert run["stop_reason"] == "max_cost" and run.get("limit_reason") == expected
            assert run["budget"]["total_cost_usd"] < cost and not any(item["sent"] for item in run["usage"])
            for selector in ("#managed-runs", "#managed-attempt", "#outcome", "#managed-events"):
                content = await page.locator(selector).text_content()
                assert text in content and "已达费用上限" not in content, selector
            await page.reload()
            await choose(page, uid)
            assert text in await page.locator("#outcome").inner_text()
            await logout(page)
        print(json.dumps({"limit_reason": expected, "sent": 0}), flush=True)


async def browsers(directory: Path, chrome: Path, archive: Path | None, limit_history: Path | None) -> None:
    repo = dirty_repo(directory / "limiter")
    ini = shutil.copytree(INI_TASK.repo_path, directory / "ini")
    pool = ModelRequestPool(1)
    app = create_app(
        base_config=AgentConfig(trace_dir=directory / "traces", enable_memory=False, max_cost_usd=1),
        registered_repos={"limiter": repo, INI_TASK.task_id: ini}, allowed_repo_roots=[repo, ini],
        allowed_models={"deepseek": ["deepseek-v4-flash", "deepseek-v4-pro"]},
        db_path=directory / "history.db", managed_root=directory / "managed",
        credential_path=directory / "private" / "cli.token", preview_ttl_sec=3,
        poll_interval_sec=.03, heartbeat_interval_sec=.2, request_pool=pool,
        llm_factory=OpenAICompatibleLLMClient,
    )
    posts, errors = Counter(), []
    async with pool.slot(), listen(app) as address, async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            directory / "chrome", executable_path=chrome, headless=True, viewport={"width": 1440, "height": 900},
            args=["--disable-background-networking", "--disable-component-update", "--disable-sync",
                  "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )
        context.set_default_timeout(15000)

        def request(item):
            url = urlsplit(item.url)
            if url.hostname != "127.0.0.1" or url.username or url.password or any(
                key in url.query for key in ("token", "code", "authorization", "confirmation")
            ):
                errors.append("unexpected URL")
            if item.method == "POST":
                posts[url.path] += 1

        context.on("request", request)
        context.on("weberror", lambda event: errors.append(event.error.name))
        page = context.pages[0]
        try:
            print(json.dumps({"playwright": version("playwright"), "chrome": context.browser.version}), flush=True)
            await pair(app, page, address)
            if limit_history:
                await historical_limits(page, limit_history)
            print(json.dumps(await create_cancel(app, page, posts)), flush=True)
            print(json.dumps(await stream(app, page, repo, posts)), flush=True)
            if archive:
                print(json.dumps({"archive": await compare_dom(page, projected_history(archive, directory))}), flush=True)
            print(json.dumps(await deliver(app, page, address, repo, posts)), flush=True)
            print(json.dumps(await approvals(app, page, address, posts)), flush=True)
            await logout(page)
            assert not await page.locator("#managed-runs").inner_text()
            await empty_service(page, directory / "empty", posts)
            await preflight_limits(page, directory, ini)
            assert not errors, errors
        except Exception:
            for row in await app.state.run_store.list_managed(app.state.access.owner_id):
                detail = await app.state.run_store.detail(app.state.access.owner_id, row["run_id"])
                print({"seq": row["last_seq"], "state": row["status"], "nodes": [n["node_id"] for n in detail["nodes"]]},
                      flush=True)
            print({"browser_errors": errors, "posts": sum(posts.values())}, flush=True)
            raise
        finally:
            await context.close()


async def empty_service(page: Page, directory: Path, posts: Counter) -> None:
    """安装后无仓库和模型凭据，明确指出登记方法。会话过期后不重发请求。"""
    app = create_app(base_config=AgentConfig(trace_dir=directory / "traces", enable_memory=False),
                     allowed_repo_roots=[], registered_repos={}, db_path=directory / "empty.db", session_ttl_sec=3)
    async with listen(app) as address:
        await pair(app, page, address)
        await page.locator("#new-managed").click()
        await visible(page, "#register-command")
        assert await page.locator("#managed-create").is_disabled()
        assert "登记" in await page.locator("#config-status").inner_text()
        assert "可用模型" in await page.locator("#config-status").inner_text()
        await page.keyboard.press("Escape")
        await asyncio.sleep(app.state.access.session_ttl + .1)
        await page.locator("#refresh-list").click()
        await visible(page, "#pair-code")
        assert "失效" in await page.locator("#pair-error").inner_text()
        assert posts["/api/v2/runs"] == 1
        print(json.dumps({"empty_create_disabled": True, "expired_pairing": True}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", type=Path, required=True, help="真实 Chrome 或 Chromium 可执行文件")
    parser.add_argument("--archive", type=Path, help="可选的已停止服务数据库，仅比较原有事件投影")
    parser.add_argument("--limit-history", type=Path, help="可选的含 request_limit 及未细分 max_cost 的旧投影库")
    args = parser.parse_args()
    parent = ROOT / ".tmp_sandbox" / "upgrade" / "c7"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="console-", dir=parent) as work:
        tempfile.tempdir = work
        os.environ.update(TEMP=work, TMP=work, TMPDIR=work)
        asyncio.run(browsers(Path(work), args.chrome.resolve(strict=True), args.archive, args.limit_history))


if __name__ == "__main__":
    main()

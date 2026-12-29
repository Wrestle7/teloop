"""本机网页入口。对话和后台任务共用一次性配对和同源浏览器会话。"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
from pathlib import Path
import re
import secrets
import socket
from typing import Annotated, Literal
import webbrowser

from fastapi import FastAPI, HTTPException, Path as HTTPPath
from fastapi.responses import FileResponse, StreamingResponse
import httpx
from markdown_it import MarkdownIt
from pydantic import BaseModel, Field
import uvicorn

from agent_harness.conversation import ChatError, Conversations, MAX_MESSAGE
from agent_harness.project_chat import decide, proposal

STATIC = Path(__file__).parent / "static"
CID = Annotated[str, HTTPPath(pattern=r"^[a-f0-9]{32}$")]
MARKDOWN = MarkdownIt("commonmark", {"html": False, "breaks": True}).enable("table").disable("image")


def for_web(row):
    # 只有最终回答使用排版。模型原文、终端输出和历史存储保持不变。
    if not row:
        return row
    return {**row, "formatted": MARKDOWN.render(row["answer"])}


class Message(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=MAX_MESSAGE)
    key: str = Field(pattern=r"^[a-f0-9]{32}$")
    mode: Literal["chat", "read", "auto"] = "auto"


class Choice(BaseModel, extra="forbid", strict=True):
    nonce: str
    allow: bool


class Review(BaseModel, extra="forbid", strict=True):
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    apply: bool


def install_chat(app: FastAPI, chat: Conversations):
    active = {}
    waiting = {}

    async def shutdown():
        pending = [job[0] for job in active.values()]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "chat.html", headers={
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                      "object-src 'none'; form-action 'self'; frame-src 'none'",
        })

    @app.get("/static/{name}", include_in_schema=False)
    async def asset(name: str):
        if not re.fullmatch(r"[a-z-]+\.(js|css|svg)", name) or not (STATIC / name).is_file():
            raise HTTPException(404)
        return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})

    @app.get("/api/conversations")
    async def recent():
        return {"items": chat.recent(), "workspace": chat.workspace,
                "model": chat.config.model, "configured": chat.config.has_api_key}

    @app.get("/api/conversations/{cid}")
    async def history(cid: CID):
        chat.recover(cid)
        return [for_web(row) for row in chat.history(cid)]

    @app.get("/api/conversations/{cid}/draft")
    async def draft(cid: CID):
        return {"draft": proposal(chat, cid), "granted": cid in chat.grants}

    @app.post("/api/conversations/{cid}/draft")
    async def review(cid: CID, body: Review):
        try:
            label = await asyncio.to_thread(decide, chat, cid, body.version, body.apply)
            return {"label": label}
        except ChatError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/conversations/{cid}/revoke")
    async def revoke(cid: CID):
        if cid in active:
            raise HTTPException(409, "请先停止当前回复。")
        chat.grants.discard(cid)
        return {"granted": False}

    @app.post("/api/conversations/{cid}/decision")
    async def decision(cid: CID, body: Choice):
        current = waiting.get(cid)
        if not current or current[0] != body.nonce or current[1].done():
            raise HTTPException(409, "请求已失效，请查看最新进度。")
        current[1].set_result(body.allow)
        return {"ok": True}

    @app.post("/api/conversations/{cid}/messages")
    async def send(cid: CID, body: Message):
        if cid in active:
            if active[cid][1] != body:
                raise HTTPException(409, "这段对话正在回复，请稍后再试。")
            return {"key": body.key}
        if not body.text.strip() or not chat.config.has_api_key:
            raise HTTPException(422, "请检查消息内容和模型密钥。")
        chunks = []

        async def confirm(kind, detail):
            future = asyncio.get_running_loop().create_future()
            nonce = secrets.token_hex(16)
            waiting[cid] = (nonce, future)
            chunks.append({"approval": {"nonce": nonce, "kind": kind, "detail": detail}})
            try:
                return await asyncio.wait_for(future, timeout=300)
            except asyncio.TimeoutError:
                return False
            finally:
                waiting.pop(cid, None)
                chunks.append({"approval": None})

        task = asyncio.create_task(chat.send(
            cid, body.text, body.key, lambda text: chunks.append({"delta": text}),
            mode=body.mode, confirm=confirm, action=lambda e: chunks.append({"action": e})))
        active[cid] = (task, body, chunks)

        def finished(done):
            active.pop(cid, None)
            if not done.cancelled():
                exc = done.exception()
                if exc and not isinstance(exc, ChatError):
                    logging.getLogger(__name__).error("保存对话失败：%s", type(exc).__name__)

        task.add_done_callback(finished)
        await asyncio.sleep(0)
        if task.done() and not task.cancelled() and task.exception():
            if isinstance(task.exception(), ChatError):
                raise HTTPException(409, str(task.exception()))
            raise HTTPException(500, "对话未保存，请检查本机存储。")
        return {"key": body.key}

    @app.post("/api/conversations/{cid}/stop")
    async def stop(cid: CID, key: str):
        if cid in active and active[cid][1].key == key:
            active[cid][0].cancel()
            return {"stopping": True}
        return {"stopping": False}

    @app.get("/api/conversations/{cid}/events")
    async def events(cid: CID, key: str):
        async def lines():
            seen = 0
            while cid in active and active[cid][1].key == key:
                chunks = active[cid][2]
                if len(chunks) > seen:
                    data = "".join(json.dumps(event) + "\n" for event in chunks[seen:])
                    seen = len(chunks)
                    yield data
                await asyncio.sleep(.06)
            # 终端也可能持有写锁。刷新页面不影响正在出站的请求。
            while True:
                chat.recover(cid)
                row = next((t for t in reversed(chat.history(cid)) if t["key"] == key), None)
                if not row or row["status"] != "running":
                    break
                await asyncio.sleep(.5)
            yield json.dumps({"end": for_web(row)}) + "\n"

        return StreamingResponse(lines(), media_type="application/x-ndjson")

    return shutdown


def serve(app: FastAPI, host: str, port: int, no_open: bool, *, reopen: bool = False) -> int:
    host = "127.0.0.1" if host == "localhost" else host
    base = "http://" + ("[::1]" if host == "::1" else host)
    with socket.socket(socket.AF_INET6 if host == "::1" else socket.AF_INET) as sock:
        try:
            sock.bind((host, port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE or not reopen or no_open:
                raise
            # 重复双击只打开已运行的首页，绝不向占用端口的程序发送凭据。
            address = f"{base}:{port}/"
            try:
                response = httpx.get(address, timeout=2, trust_env=False, follow_redirects=False)
            except httpx.HTTPError as error:
                raise OSError(f"端口 {port} 被占用，未能确认本机服务。") from error
            if response.status_code != 200 or response.content != (STATIC / "chat.html").read_bytes():
                raise OSError(f"端口 {port} 已被其他服务占用。") from exc
            print(f"teloop 已启动，正在打开 {address}")
            webbrowser.open(address)
            return 0
        sock.listen()
        origin = f"{base}:{sock.getsockname()[1]}"

        async def launch():
            access = app.state.access
            url = f"{origin}/#{await access.issue_pairing()}"
            print(f"teloop · 本机对话 · {app.state.managed_service.base_config.model}\n"
                  f"仅限本人使用的启动链接（{access.pairing_ttl:g} 秒内有效）\n"
                  f"{url}\n按 Ctrl+C 关闭服务。", flush=True)
            if not no_open:
                asyncio.create_task(asyncio.to_thread(webbrowser.open, url))

        app.state.launch = launch
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning", proxy_headers=False))
        server.run(sockets=[sock])
    return 0

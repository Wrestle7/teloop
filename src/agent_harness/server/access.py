"""同机 CLI 私有凭据、一次配对与浏览器会话。数据库只保存凭据的摘要。"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from ipaddress import ip_address
import os
from pathlib import Path
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from filelock import FileLock
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_harness.server.storage import SQLiteRunStore
from agent_harness.tools.development import create_exclusive


COOKIE = "teloop_session"


def digest(value: str) -> str:
    return sha256(value.encode("utf8")).hexdigest()


def create_private_file(path: Path, data: bytes) -> None:
    """服务凭据和本机写回确认共用相同的私有文件限制。"""
    if path.resolve() != path.absolute() or path.exists():
        raise ValueError("私有文件不可覆盖或通过链接创建")
    if os.name == "nt":
        from agent_harness.server.windows_key import create_private

        create_private(path, data)
    else:
        create_exclusive(path, data)


def read_private_file(path: Path, *, max_size: int) -> bytes:
    if path.resolve() != path.absolute():
        raise ValueError("私有凭据不允许使用链接")
    stat = path.stat()
    if not path.is_file() or stat.st_nlink != 1 or stat.st_size > max_size:
        raise ValueError("本机凭据不是独立私有文件")
    if os.name == "posix" and (stat.st_uid != os.getuid() or stat.st_mode & 0o077):
        raise ValueError("本机凭据仅允许当前用户读写")
    if os.name == "nt":
        from agent_harness.server.windows_key import validate_key

        validate_key(path)
    with path.open("rb") as stream:
        if not os.path.samestat(stat, os.fstat(stream.fileno())):
            raise ValueError("读取期间私有文件已变化")
        data = stream.read(max_size + 1)
        if len(data) != stat.st_size:
            raise ValueError("读取期间私有文件长度已变化")
        return data


def read_cli_key(path: Path) -> str:
    value = read_private_file(path, max_size=512).decode("ascii").strip()
    if not 32 <= len(value) <= 512 or not value.isprintable() or any(ch.isspace() for ch in value):
        raise ValueError("本机凭据无效")
    return value


def _load_key(path: Path) -> str:
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    if path.resolve() != path.absolute():
        raise ValueError("私有凭据不允许使用链接")
    with FileLock(str(path) + ".lock", timeout=10):
        if not path.exists():
            data = (secrets.token_urlsafe(32) + "\n").encode("ascii")
            create_private_file(path, data)
        return digest(read_cli_key(path))


@dataclass(frozen=True, slots=True)
class Principal:
    owner_id: str
    kind: str
    holder: str


class LocalAccess:
    def __init__(self, store: SQLiteRunStore, credential_path: Path, *,
                 pairing_ttl_sec: float = 120, session_ttl_sec: float = 43200):
        self.store = store
        self.credential_path = credential_path.absolute()
        self.pairing_ttl = pairing_ttl_sec
        self.session_ttl = session_ttl_sec
        self._key = ""
        self.owner_id = ""

    async def start(self) -> None:
        self._key = await asyncio.to_thread(_load_key, self.credential_path)
        self.owner_id = digest("local:" + self._key)

        def init(db: sqlite3.Connection) -> str:
            db.execute("CREATE TABLE IF NOT EXISTS local_owner (slot INTEGER PRIMARY KEY, owner_id TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO local_owner VALUES (1,?)", (self.owner_id,))
            db.execute("CREATE TABLE IF NOT EXISTS pairings (digest TEXT PRIMARY KEY, "
                       "owner_id TEXT NOT NULL, expires REAL NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS web_sessions (digest TEXT PRIMARY KEY, "
                       "owner_id TEXT NOT NULL, origin TEXT NOT NULL, expires REAL NOT NULL)")
            return db.execute("SELECT owner_id FROM local_owner WHERE slot=1").fetchone()[0]

        self.store.legacy_owner = await self.store.write(init)

    async def issue_pairing(self) -> str:
        code = secrets.token_urlsafe(24)

        def issue(db: sqlite3.Connection) -> None:
            db.execute("DELETE FROM pairings WHERE owner_id=? OR expires<=?", (self.owner_id, time.time()))
            db.execute("INSERT INTO pairings VALUES (?,?,?)", (digest(code), self.owner_id, time.time() + self.pairing_ttl))

        await self.store.write(issue)
        return code

    async def exchange(self, code: str, origin: str) -> str:
        token = secrets.token_urlsafe(32)

        def pair(db: sqlite3.Connection) -> None:
            now = time.time()
            consumed = db.execute("DELETE FROM pairings WHERE digest=? AND owner_id=? AND expires>?",
                                  (digest(code), self.owner_id, now))
            if consumed.rowcount != 1:
                raise HTTPException(401, "配对凭据无效或已过期")
            db.execute("DELETE FROM web_sessions WHERE expires<=?", (now,))
            db.execute("INSERT INTO web_sessions VALUES (?,?,?,?)",
                       (digest(token), self.owner_id, origin, now + self.session_ttl))

        await self.store.write(pair)
        return token

    def authenticate_cli(self, authorization: str) -> Principal:
        if (self._key and authorization.startswith("Bearer ")
                and compare_digest(digest(authorization[7:]), self._key)):
            return Principal(self.owner_id, "cli", self._key)
        raise HTTPException(401, "CLI 凭据无效")

    async def authenticate(self, request: Request, origin: str) -> Principal:
        if not self._key:
            raise HTTPException(503, "本机服务尚未就绪")
        auth = request.headers.getlist("authorization")
        if auth:
            if len(auth) != 1:
                raise HTTPException(401, "CLI 凭据不明确")
            return self.authenticate_cli(auth[0])
        cookie = request.cookies.get(COOKIE)
        if not cookie:
            raise HTTPException(401, "请先进行本机配对")
        key = digest(cookie)
        found = await self.store.read(lambda db: db.execute(
            "SELECT 1 FROM web_sessions WHERE digest=? AND origin=? AND expires>? AND owner_id=?",
            (key, origin, time.time(), self.owner_id),
        ).fetchone())
        if not found:
            raise HTTPException(401, "会话无效或已过期")
        return Principal(self.owner_id, "session", key)

    async def logout(self, actor: Principal) -> None:
        await self.store.write(lambda db: db.execute(
            "DELETE FROM web_sessions WHERE digest=? AND owner_id=?", (actor.holder, actor.owner_id),
        ).rowcount)


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _same_origin(request: Request) -> str:
    """仅信任实际 Host 与本机监听端口，不从转发头或 URL 参数恢复身份。"""
    host = request.headers.get("host", "").lower()
    if len(request.headers.getlist("host")) != 1 or any(c in host for c in "@/\\?#% "):
        raise HTTPException(403, "本机来源不符")
    origin = f"{request.scope['scheme']}://{host}"
    try:
        parsed = urlsplit(origin)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise HTTPException(403, "本机来源不符") from exc
    server = request.scope.get("server")
    if (not request.client or not _loopback(request.client.host) or not _loopback(parsed.hostname or "")
            or (server and server[1] and port != server[1])):
        raise HTTPException(403, "服务仅接受本机同源访问")
    origins = request.headers.getlist("origin")
    if origins and origins != [origin]:
        raise HTTPException(403, "同源检查失败")
    if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
        raise HTTPException(403, "跨站请求已拒绝")
    return origin


class LocalGuard:
    """在解析请求体、开始 SSE 或向路由派发之前完成身份和来源检查。"""

    def __init__(self, app: ASGIApp, access: LocalAccess | None):
        self.app = app
        self.access = access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        try:
            await self._verify(Request(scope))
        except HTTPException as exc:
            response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return

        async def guarded(message):
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                headers.extend([(b"cache-control", b"no-store"), (b"referrer-policy", b"no-referrer"),
                                (b"x-content-type-options", b"nosniff")])
            await send(message)

        await self.app(scope, receive, guarded)

    async def _verify(self, request: Request) -> None:
        path = request.scope["path"]
        if self.access is None:
            # 独立 v1 的原生客户端限回环 TCP，浏览器另查同源。进程内 ASGI 可没有网络端点。
            if request.client:
                try:
                    peer = ip_address(request.client.host)
                except ValueError:
                    peer = None
                if peer and not peer.is_loopback:
                    raise HTTPException(403, "旧版服务仅接受本机访问")
            if "origin" in request.headers or "sec-fetch-site" in request.headers:
                _same_origin(request)
            return
        origin = _same_origin(request)
        if path == "/api/conversations" or path.startswith("/api/conversations/"):
            allowed = {"key"} if path.endswith(("/events", "/stop")) else set()
        else:
            allowed = {"probe_mcp"} if path == "/api/v2/capabilities" else {"limit", "after"}
        if set(request.query_params) - allowed:
            raise HTTPException(422, "不接受其他查询参数")
        request.state.origin = origin
        if path == "/api/v2/session" and request.method == "POST":
            if request.headers.get("origin") != origin:
                raise HTTPException(403, "配对需要同源页面")
            return
        actor = await self.access.authenticate(request, origin)
        if (actor.kind == "session" and request.method not in {"GET", "HEAD"}
                and request.headers.get("origin") != origin):
            raise HTTPException(403, "浏览器操作需要同源页面")
        if path.startswith("/api/v1/") and actor.owner_id != self.access.store.legacy_owner:
            raise HTTPException(404, "没有可见的旧版记录")
        request.state.actor = actor

"""本地真实路由、会话隔离、终端入口。在线核验只在显式指定时运行。"""
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from agent_harness.cli import build_parser
from agent_harness.config import AgentConfig
from agent_harness.conversation import ChatError, Conversations, MAX_MESSAGE
from agent_harness.server import create_app
from agent_harness.server.chat import MARKDOWN
from tests.test_v2_api import listen
from agent_harness.terminal import attach


def test_chat_entrypoints():
    parser = build_parser()
    assert parser.parse_args([]).command is None
    assert parser.parse_args(["-c"]).latest
    assert parser.parse_args(["chat", "-r"]).pick
    assert parser.parse_args(["web", "--no-open"]).no_open
    assert parser.parse_args(["web"]).port == 8000
    assert parser.parse_args(["serve", "--managed"]).command == "web"
    assert parser.parse_args(["web", "--port", "0"]).port == 0


async def test_local_login_and_origin(tmp_path):
    root = Path(__file__).resolve().parents[1]
    app = create_app(base_config=AgentConfig(), registered_repos={}, db_path=tmp_path / "web.db",
                     chat_home=tmp_path, chat_workspace=root)
    async with listen(app) as origin, httpx.AsyncClient(base_url=origin, trust_env=False) as web:
        assert 'id="messages"' in (await web.get("/")).text
        assert (await web.get("/static/chat.js")).is_success
        assert (await web.get("/api/conversations")).status_code == 401
        assert (await web.get("/api/v2/runs")).status_code == 401
        login = "/api/v2/session"
        body = {"code": await app.state.access.issue_pairing()}
        assert (await web.post(login, json=body, headers={"Origin": "https://example.org"})).status_code == 403
        assert (await web.post(login, json=body)).status_code == 403
        web.headers["Origin"] = origin
        session = await web.post(login, json=body)
        assert session.is_success and "httponly" in session.headers["set-cookie"].lower()
        assert (await web.post(login, json=body)).status_code == 401
        assert (await web.get("/api/v2/runs")).json() == []
        assert (await web.get("/api/conversations")).json()["items"] == []
        assert (await web.get("/api/conversations", headers={"Host": "example.org"})).status_code == 403
        assert (await web.get("/api/conversations/invalid")).status_code == 422
        assert (await web.get("/api/conversations?key=test")).status_code == 422
        path = "/api/conversations/" + uuid4().hex
        assert (await web.post(path + "/messages", json={"key": uuid4().hex, "text": "  "})).status_code == 422
        assert (await web.get(path + "/events?key=" + uuid4().hex)).json() == {"end": None}
        assert (await web.post(path + "/stop?key=" + uuid4().hex)).json() == {"stopping": False}
        assert (await web.delete(login)).is_success
        assert (await web.get("/api/conversations")).status_code == 401
        assert (await web.get("/api/v2/runs")).status_code == 401


def test_web_markdown_uses_project_docs_as_text():
    root = Path(__file__).resolve().parents[1]
    readme = (root / "README.md").read_text(encoding="utf8")
    formatted = MARKDOWN.render(readme)
    assert "<table>" in formatted
    assert "<code>/history</code>" in formatted
    assert "<h1>teloop</h1>" in formatted
    markup = (root / "src/agent_harness/server/static/chat.html").read_text(encoding="utf8")
    escaped = MARKDOWN.render(markup)
    assert "<script" not in escaped
    assert "&lt;script" in escaped


def test_real_file_and_message_limits(tmp_path):
    root = Path(__file__).resolve().parents[1]
    chat = Conversations(AgentConfig(), root, tmp_path)
    name = "pyproject.toml"
    assert attach(chat, name).endswith((root / name).read_text(encoding="utf8"))
    with pytest.raises(ValueError):
        attach(Conversations(AgentConfig(), root / "tests", tmp_path), "../pyproject.toml")
    text = (root / "README.md").read_text(encoding="utf8")
    with pytest.raises(ChatError):
        chat.messages(uuid4().hex, text * (MAX_MESSAGE // len(text) + 3))
    with pytest.raises(ChatError):
        chat.lock("../outside")


@pytest.mark.skipif(os.getenv("TELOOP_LIVE_CHAT") != "1", reason="仅手动启用真实 DeepSeek 验收")
async def test_deepseek_resume_and_replay(tmp_path):
    root = Path(__file__).resolve().parents[1]
    cfg = AgentConfig.from_env(provider="deepseek").with_model("deepseek-flash")
    cfg = cfg.model_copy(update={"max_output_tokens": 32})
    chat = Conversations(cfg, root, tmp_path)
    cid, key = uuid4().hex, uuid4().hex
    question = "请记住数字 43，只回答好。"
    parts = []
    row = await chat.send(cid, question, key, parts.append)
    assert row["status"] == "done" and "".join(parts) == row["answer"]
    chat = Conversations(cfg, root, tmp_path)
    parts.clear()
    assert await chat.send(cid, question, key, parts.append) == row
    assert not parts
    with pytest.raises(ChatError):
        await chat.send(cid, "只回答数字", key, parts.append)
    assert Conversations(cfg, root / "tests", tmp_path).history(cid) == []
    reply = await chat.send(cid, "加二是多少？只回答数字。", uuid4().hex, parts.append)
    assert reply["status"] == "done" and reply["answer"].strip() == "45"
    assert len(chat.history(cid)) == 2
    print("DeepSeek 总 Token", row["tokens"] + reply["tokens"])

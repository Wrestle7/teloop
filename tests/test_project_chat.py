"""直接运行实际工具、SQLite 持久化和 Git 补丁校验，无外部模型费用。"""
import json
from pathlib import Path
import shutil
import time
from uuid import uuid4

import pytest

from agent_harness.config import AgentConfig
from agent_harness.conversation import ChatError, Conversations
from agent_harness.project_chat import ProjectTurn, decide, proposal
from agent_harness.sandbox.candidate import freeze_candidate
from agent_harness.schemas import ToolCall
from agent_harness.trace import JsonlTraceWriter


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def session(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy2(ROOT / "README.md", repo)
    chat = Conversations(AgentConfig(), repo, tmp_path / "home")
    cid = uuid4().hex
    with chat.db() as db:
        db.execute("INSERT INTO conversations VALUES (?,?,?,?)",
                   (cid, chat.workspace, repo.name, time.time_ns()))
    return chat, cid, repo


async def execute(turn, name, **params):
    trace = JsonlTraceWriter(turn.chat.home / "traces", uuid4().hex, on_event=turn.observe)
    call = ToolCall(id=uuid4().hex, name=name, arguments_raw=json.dumps(params))
    trace.write_event(1, "tool_call", call.model_dump())
    result = await turn.registry().execute(call, permission_policy=turn, trace=trace, step=1)
    if result.ok and turn.changed:
        turn.save(trace.run_id, freeze_candidate(turn.box))
    return result


async def test_restricted_access_and_cleanup(session):
    chat, cid, repo = session
    events = []
    turn = ProjectTurn(chat, cid, "read", None, events.append)
    assert set(s.name for s in turn.registry().list_specs()) == {"list_files", "read_file", "grep"}
    assert (await execute(turn, "read_file", path="README.md")).error_type == "permission_denied"
    assert not turn.ready
    chat.grants.add(cid)
    turn = ProjectTurn(chat, cid, "auto", None, events.append)
    shutil.copy2(ROOT / "README.md", repo / "credentials.json")
    try:
        assert not (await execute(turn, "read_file", path="credentials.json")).ok
        assert (await execute(turn, "list_files")).ok
        assert not (turn.box.root / "credentials.json").exists()
        assert (await execute(turn, "run_pytest")).error_type == "permission_denied"
        assert (await execute(turn, "run_command")).error_type == "unknown_tool"
        assert not (await execute(turn, "read_file", path="../README.md")).ok
    finally:
        turn.box.cleanup()
    assert not list(chat.home.glob("agent-harness-*"))


async def first_draft(chat, cid, repo):
    chat.grants.add(cid)
    turn = ProjectTurn(chat, cid, "auto", None, [].append)
    title = (repo / "README.md").read_text(encoding="utf8").splitlines()[0]
    try:
        assert (await execute(turn, "create_file", path="notes/title.md", content=title)).ok
    finally:
        turn.box.cleanup()
    assert not (repo / "notes/title.md").exists()
    return title, proposal(chat, cid)


async def test_resume_change_stale_version_and_write(session):
    chat, cid, repo = session
    title, original = await first_draft(chat, cid, repo)
    chat = Conversations(chat.config, repo, chat.home)
    assert proposal(chat, cid) == original
    assert proposal(Conversations(chat.config, ROOT, chat.home), cid) is None
    assert cid not in chat.grants
    chat.grants.add(cid)
    turn = ProjectTurn(chat, cid, "auto", None, [].append)
    try:
        assert title in (await execute(turn, "read_file", path="notes/title.md")).content
        assert (await execute(turn, "edit_file", path="notes/title.md", old_text=title, new_text=title + "\n")).ok
    finally:
        turn.box.cleanup()
    with pytest.raises(ChatError, match="草稿已变化"):
        decide(chat, cid, original["version"], True)
    assert not (repo / "notes/title.md").exists()
    current = proposal(chat, cid)
    decide(chat, cid, current["version"], True)
    assert (repo / "notes/title.md").read_bytes() == (title + "\n").encode()
    assert proposal(chat, cid) is None


async def test_external_edit_kept_and_draft_discarded(session):
    chat, cid, repo = session
    _, draft = await first_draft(chat, cid, repo)
    shutil.copy2(ROOT / "pyproject.toml", repo)
    with pytest.raises(ChatError, match="工作目录有新变化"):
        decide(chat, cid, draft["version"], True)
    assert not (repo / "notes/title.md").exists()
    (repo / "notes").mkdir()
    shutil.copy2(repo / "README.md", repo / "notes/title.md")
    with pytest.raises(ChatError, match="冲突"):
        decide(chat, cid, draft["version"], True)
    decide(chat, cid, draft["version"], False)
    assert proposal(chat, cid) is None
    assert (repo / "notes/title.md").read_bytes() == (repo / "README.md").read_bytes()

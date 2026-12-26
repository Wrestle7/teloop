"""真实本机 TCP、两台同库服务进程、系统权限和真实终态。全程不创建模型客户端。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import sys

import httpx
from httpx_sse import aconnect_sse
import pytest
import uvicorn

from agent_harness.config import AgentConfig
from agent_harness.loop.checkpoint import Checkpoint
from agent_harness.runtime import RunSpec, open_run
from agent_harness.runtime.delivery import publish_delivery
from agent_harness.sandbox.patch import manifest_digest, repository_lock
from agent_harness.schemas import ToolCall
from agent_harness.server import create_app
from agent_harness.server.access import COOKIE, Principal, _load_key
from agent_harness.server.artifacts import Artifacts
from agent_harness.server.managed_store import StoreError
from agent_harness.server.projection import TraceProjector
from agent_harness.server.service import repo_identity
from agent_harness.trace import JsonlTraceWriter
from tests.test_delivery_recovery import ROOT, SOURCE, TASK, dirty_repo, finish, worker_env


def local_app(folder: Path, repo: Path, *, user: str = "owner", **options):
    return create_app(
        base_config=AgentConfig(trace_dir=folder / "history"), allowed_repo_roots=[repo],
        registered_repos={"limiter": repo}, db_path=folder / "history.db", managed_root=folder / "private",
        credential_path=folder / ".private" / f"{user}.token", poll_interval_sec=.02,
        heartbeat_interval_sec=.25, **options,
    )


@asynccontextmanager
async def listen(app, *, ws="none"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, ws=ws,
                                               proxy_headers=False))
        job = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    if job.done():
                        await job
                        raise RuntimeError("本机服务未启动")
                    await asyncio.sleep(.01)
            yield address
        finally:
            server.should_exit = True
            await asyncio.wait_for(job, timeout=30)


def cli(app, address: str) -> httpx.AsyncClient:
    token = app.state.access.credential_path.read_text(encoding="ascii").strip()
    return httpx.AsyncClient(base_url=address + "/api/v2/", headers={"Authorization": "Bearer " + token},
                             timeout=20, trust_env=False)


async def second_server(folder: Path):
    async with listen(local_app(folder, folder / "repo")) as address:
        (folder / "ready").write_text(address, encoding="ascii")
        async with asyncio.timeout(90):
            while not (folder / "shutdown").exists():
                await asyncio.sleep(.03)


@asynccontextmanager
async def other_process(folder: Path):
    env = worker_env(folder)
    env["PYTHONPATH"] += os.pathsep + str(ROOT)
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "tests.test_v2_api", str(folder),
                                                env=env, cwd=folder)
    try:
        ready = folder / "ready"
        async with asyncio.timeout(40):
            while not ready.exists() or ready.stat().st_size == 0:
                if proc.returncode is not None:
                    raise RuntimeError("第二进程启动失败")
                await asyncio.sleep(.05)
        yield ready.read_text(encoding="ascii")
    finally:
        (folder / "shutdown").touch()
        assert await asyncio.wait_for(proc.wait(), timeout=30) == 0


async def unregistered(app, repo: Path):
    """真实编辑、运行正式 pytest、保存终态并公布完整目录，暂不执行服务的产物登记。"""
    access, store, service = app.state.access, app.state.run_store, app.state.managed_service
    path = service.checkpoint_path("delivery")
    saved = await finish(path, repo)
    request = {"repo_alias": "limiter", "task": saved.task, "mode": "dev", "_repo_identity": repo_identity(repo)}
    row, created = await store.create_attempt(access.owner_id, saved.run_id, key=saved.run_id,
                                               fingerprint=manifest_digest(request), request=request,
                                               config_digest=saved.binding, max_active=1)
    assert created
    await store.sync_checkpoint(saved.run_id, row["generation"], saved)
    receipt = await asyncio.to_thread(publish_delivery, saved.delivery, path.parent / "deliveries")
    await store.transition(saved.run_id, row["generation"], "finished", stop_reason=saved.stop,
                           summary={"budget": saved.budget.model_dump(mode="json"),
                                    "candidate_digest": saved.delivery.candidate_digest})
    return saved, receipt


async def finalize(client: httpx.AsyncClient):
    detail = (await client.get("runs/delivery")).raise_for_status().json()
    assert not detail["artifacts"]
    for _ in range(2):
        result = await client.post("runs/delivery/finalize", json={"state_version": detail["state_version"]})
        detail = result.raise_for_status().json()
        assert len(detail["artifacts"]) == 2
    return {a["kind"]: a for a in detail["artifacts"]}


def test_local_key_new_file_and_existing_permissions(tmp_path):
    key = tmp_path / "client.token"
    assert _load_key(key) == _load_key(key)
    existing = tmp_path / "not-private"
    existing.touch()
    if os.name == "nt":
        import win32security as security

        def descriptor(file):
            return security.GetNamedSecurityInfo(str(file), security.SE_FILE_OBJECT,
                                                 security.DACL_SECURITY_INFORMATION)

        acl = descriptor(key)
        assert acl.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED
        assert acl.GetSecurityDescriptorDacl().GetAceCount() == 1
        old = descriptor(existing).GetSecurityDescriptorControl()
        with pytest.raises(ValueError, match="仅允许当前用户"):
            _load_key(existing)
        assert descriptor(existing).GetSecurityDescriptorControl() == old
    else:
        assert not key.stat().st_mode & 0o077
        existing.chmod(0o644)
        with pytest.raises(ValueError, match="当前用户"):
            _load_key(existing)
        assert existing.stat().st_mode & 0o777 == 0o644
    assert not existing.read_bytes()


async def test_persistent_private_locations_agree_before_model_or_workspace_write(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    cfg = AgentConfig(trace_dir=tmp_path / "trace")
    request = {"repo_alias": "limiter", "task": TASK}
    options = dict(base_config=cfg, registered_repos={"limiter": repo}, db_path=tmp_path / "api.db")
    async with open_run(RunSpec.create(source="managed", repo=repo, config=cfg, task=TASK)) as session:
        for dirname in (".tmp_sandbox", "src"):
            root = repo / dirname / "managed"
            with pytest.raises(ValueError, match="私有材料"):
                create_app(**options, managed_root=root)
            with pytest.raises(ValueError, match="源仓库"):
                Checkpoint(root / "checkpoint.json", session.sandbox, resume=False)
            assert not root.exists()
        for dirname in ("runs", ".private", ".agent_harness"):
            root = repo / dirname / "managed"
            service = create_app(**options, managed_root=root).state.managed_service
            # 路径校验通过后到达真实配置校验。没有密钥，不能启动模型。
            with pytest.raises(StoreError, match="凭据") as stop:
                await service._spec(dict(request), "delivery", "delivery", resume=False)
            assert stop.value.status_code == 422
            checkpoint = Checkpoint(service.checkpoint_path("delivery"), session.sandbox, resume=False)
            assert checkpoint.path.parent.is_dir()


async def test_local_origin_one_time_pairing_and_no_query_auth(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    app = local_app(tmp_path, repo, pairing_ttl_sec=1.5)
    async with listen(app) as address, cli(app, address) as machine, httpx.AsyncClient(
            base_url=address + "/api/v2/", trust_env=False, timeout=15) as browser:
        assert (await browser.get("runs")).status_code == 401
        assert (await browser.get("runs", params={"token": ""})).status_code == 422
        assert (await machine.get("runs", headers={"Host": "invalid.example"})).status_code == 403
        assert (await machine.get("runs", headers={"Origin": "null"})).status_code == 403
        assert (await machine.get("runs", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await machine.post("runs", headers={"Idempotency-Key": "test"},
                                   json={"repo_alias": "limiter", "task": TASK, "repo_path": str(repo)})).status_code == 422
        req = {"repo_alias": "limiter", "task": TASK}
        assert (await machine.post("runs", json=req)).status_code == 422
        assert (await machine.post("runs", headers={"Idempotency-Key": "no-key"}, json=req)).status_code == 422
        assert (await machine.post("runs", headers={"Idempotency-Key": "unregistered"},
                                   json={**req, "repo_alias": repo.name})).status_code == 403
        first = (await machine.post("pairing")).raise_for_status().json()
        current = (await machine.post("pairing")).raise_for_status().json()
        same = {"Origin": address}
        assert (await browser.post("session", headers=same, json={"code": first["code"]})).status_code == 401
        body = {"code": current["code"]}
        assert (await browser.post("session", json=body)).status_code == 403
        assert (await browser.post("session", headers={"Origin": "http://localhost"}, json=body)).status_code == 403
        pairs = await asyncio.gather(*(browser.post("session", headers=same, json=body) for _ in range(8)))
        assert [p.status_code for p in pairs].count(200) == 1
        assert [p.status_code for p in pairs].count(401) == 7
        header = next(p for p in pairs if p.status_code == 200).headers["set-cookie"].lower()
        assert "httponly" in header and "samesite=strict" in header
        assert COOKIE in browser.cookies
        assert (await browser.get("runs")).raise_for_status().json() == []
        assert (await browser.post("pairing", headers=same)).status_code == 403
        assert (await browser.delete("session")).status_code == 403
        assert (await browser.delete("session", headers=same)).status_code == 200
        assert (await browser.get("runs")).status_code == 401
        expired = (await machine.post("pairing")).raise_for_status().json()
        await asyncio.sleep(1.6)
        assert (await browser.post("session", headers=same, json={"code": expired["code"]})).status_code == 401
        database = app.state.run_store.db_path
        secrets = [app.state.access.credential_path.read_bytes().strip(), current["code"].encode()]
        assert all(s not in file.read_bytes() for s in secrets for file in database.parent.glob("history.db*"))


@asynccontextmanager
async def read_workload(app, repo: Path):
    """连续调用受控读取工具。登记、投影和状态都通过托管服务的持久化接口。"""
    store, service = app.state.run_store, app.state.managed_service
    owner, run_id = app.state.access.owner_id, "read-limiter"
    request = {"repo_alias": "limiter", "task": TASK, "_repo_identity": repo_identity(repo)}
    spec = RunSpec.create(source="managed", config=service.base_config, repo=repo, task=TASK,
                          repo_label="limiter", run_id=run_id, checkpoint_path=service.checkpoint_path(run_id))
    row, created = await store.create_attempt(owner, run_id, key=run_id, request=request,
                                              fingerprint=manifest_digest(request), config_digest=spec.binding_digest,
                                              max_active=service.max_active)
    assert created
    trace = JsonlTraceWriter(service.trace_dir(run_id), run_id)
    projector = TraceProjector(store, run_id, row["generation"], trace.trace_dir)
    async with open_run(spec) as session:
        async def read_files(total):
            paths = [p.relative_to(repo).as_posix() for p in sorted((repo / "src").glob("*.py")) if p.stat().st_size]
            for index in range(1, total + 1):
                source = paths[(index - 1) % len(paths)]
                call = ToolCall(id=f"read-{index}", name="read_file", arguments_raw=json.dumps({"path": source}))
                trace.write_event(index, "tool_call", call.model_dump(mode="json"))
                result = await session.registry.execute(call, permission_policy=session.policy, trace=trace, step=index)
                assert result.ok
            await projector.flush(final=True)

        yield run_id, read_files
    await store.transition(run_id, row["generation"], "finished")


async def test_sse_disconnect_then_reconnect_after_over_512_durable_events(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    app = local_app(tmp_path, repo)
    async with listen(app) as address, cli(app, address) as client:
        async with read_workload(app, repo) as (run_id, read_files):
            endpoint = f"runs/{run_id}/events"
            async with aconnect_sse(client, "GET", endpoint) as initial:
                first = await anext(initial.aiter_sse())
                assert first.id == "1" and first.event == "run_accepted"
            assert (await client.get(f"runs/{run_id}")).json()["status"] == "running"
            await read_files(265)
        async with aconnect_sse(client, "GET", endpoint, params={"after": 0},
                                headers={"Last-Event-ID": first.id}) as stream:
            events = [e async for e in stream.aiter_sse()]
        detail = (await client.get(f"runs/{run_id}")).raise_for_status().json()
        assert len(events) > 512 and len(detail["attempts"]) == 1
        assert [int(e.id) for e in events] == list(range(2, detail["last_seq"] + 1))
        assert all(int(e.id) == e.json()["seq"] and e.json()["run_id"] == run_id for e in events)
        assert sum(e.event == "tool_result" for e in events) == 265 and events[-1].event == "run_terminal"
        original = app.state.managed_service.trace_dir(run_id) / f"{run_id}.jsonl"
        assert "class SlidingWindowRateLimiter" in original.read_text(encoding="utf8")
        assert all("class SlidingWindowRateLimiter" not in e.data and tmp_path.name not in e.data for e in events)
        assert (await client.get(endpoint, params={"after": detail["last_seq"] + 1})).status_code == 409
        count = await app.state.run_store.trim_events(app.state.access.owner_id, run_id, through=2)
        assert count == 2 and (await client.get(endpoint, params={"after": 1})).status_code == 410


async def test_idle_sse_delivers_next_event_and_expires_browser_session(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    app = local_app(tmp_path, repo, session_ttl_sec=1.5)
    async with listen(app) as address, cli(app, address) as client, httpx.AsyncClient(
            base_url=address + "/api/v2/", trust_env=False, timeout=10) as browser:
        async with read_workload(app, repo) as (uid, read_files):
            pairing = (await client.post("pairing")).raise_for_status().json()
            reply = await browser.post("session", json={"code": pairing["code"]}, headers={"Origin": address})
            reply.raise_for_status()
            async with aconnect_sse(browser, "GET", f"runs/{uid}/events") as source:
                events = source.aiter_sse()
                assert (await anext(events)).id == "1"
                await asyncio.sleep(.4)
                await read_files(1)
                first = await anext(events)
                assert first.id == "2" and first.event == "tool_call"
                remaining = [item.event async for item in events]
                assert remaining[-1] == "session_expired" and "tool_result" in remaining
            assert (await browser.get("runs")).status_code == 401
            assert (await client.get(f"runs/{uid}")).json()["status"] == "running"


async def test_recovery_ownership_download_and_cross_process_apply(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    index = (repo / ".git/index").read_bytes()
    app = local_app(tmp_path, repo)
    async with listen(app) as address, cli(app, address) as client:
        saved, receipt = await unregistered(app, repo)
        original = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in (receipt.patch, receipt.manifest)}
        items = await finalize(client)
        assert original == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in original}
        assert all(item["candidate_digest"] == saved.delivery.candidate_digest for item in items.values())
        assert (await client.get(address + "/api/v1/runs/delivery")).status_code == 404
        assert not (await client.get(address + "/api/v1/runs")).raise_for_status().json()
        for kind, item in items.items():
            data = (await client.get("runs/delivery/artifacts/" + item["artifact_id"])).raise_for_status()
            assert sha256(data.content).hexdigest() == item["sha256"]
            assert data.content == original[receipt.patch if kind == "patch" else receipt.manifest][1]
        assert (await client.get("runs/delivery/artifacts/checkpoint.json")).status_code == 404
        patch = {"artifact_id": items["patch"]["artifact_id"]}
        other = local_app(tmp_path, repo, user="second")
        async with listen(other) as url, cli(other, url) as outsider:
            assert (await outsider.get("runs")).json() == []
            for route in ("", "/events", "/artifacts/" + patch["artifact_id"]):
                assert (await outsider.get("runs/delivery" + route)).status_code == 404
            assert (await outsider.post("runs/delivery/preview", json=patch)).status_code == 404
            assert (await outsider.get(url + "/api/v1/runs")).status_code == 404
        async with other_process(tmp_path) as url, cli(app, url) as second:
            preview = (await client.post("runs/delivery/preview", json=patch)).raise_for_status().json()
            assert preview["status"] == "before" and not preview["written"]
            assert all((repo / rel).read_bytes() == before if before is not None else not (repo / rel).exists()
                       for rel, (before, _) in saved.delivery.changes().items())
            grant = {**patch, "confirmation": preview["confirmation"], "confirm": True}
            denied = await client.post("runs/delivery/apply", json={**grant, "confirm": False})
            assert denied.status_code == 422
            attempts = await asyncio.gather(*(c.post("runs/delivery/apply", json=grant) for c in (client, second)))
            assert sorted(r.status_code for r in attempts) == [200, 409]
            assert next(r for r in attempts if r.status_code == 200).json()["written"]
            assert (await client.post("runs/delivery/apply", json=grant)).status_code == 409
        checked = (await client.post("runs/delivery/preview", json=patch)).raise_for_status().json()
        assert checked["status"] == "after" and "confirmation" not in checked
        assert all((repo / key).read_bytes() == pair[1] for key, pair in saved.delivery.changes().items())
        assert (repo / ".git/index").read_bytes() == index
        with receipt.manifest.open("ab") as out:
            out.write(b"\n")
        assert (await client.get("runs/delivery/artifacts/" + patch["artifact_id"])).status_code == 409


async def test_confirmation_expiry_and_drift(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    app = local_app(tmp_path, repo, preview_ttl_sec=.3)
    async with listen(app) as address, cli(app, address) as client:
        await unregistered(app, repo)
        patch = {"artifact_id": (await finalize(client))["patch"]["artifact_id"]}
        grant = (await client.post("runs/delivery/preview", json=patch)).raise_for_status().json()
        await asyncio.sleep(.35)
        expired = {**patch, "confirmation": grant["confirmation"], "confirm": True}
        assert (await client.post("runs/delivery/apply", json=expired)).status_code == 409
        new = (await client.post("runs/delivery/preview", json=patch)).raise_for_status().json()
        with (repo / SOURCE).open("ab") as out:
            out.write(b"\n")
        before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
        result = await client.post("runs/delivery/apply", json={**expired, "confirmation": new["confirmation"]})
        assert result.status_code == 409 and result.json()["current"]["conflicts"] == [SOURCE]
        assert before == {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}


async def started(store):
    async with asyncio.timeout(5):
        while not await store.read(lambda db: db.execute(
            "SELECT 1 FROM write_grants WHERE status='started'").fetchone()):
            await asyncio.sleep(.01)


@pytest.mark.parametrize("change", ["expired", "drift"])
async def test_confirmed_write_rechecks_grant_and_target_after_waiting_for_lock(tmp_path, change):
    repo = dirty_repo(tmp_path / "repo")
    app = local_app(tmp_path, repo, preview_ttl_sec=.8 if change == "expired" else 30)
    async with listen(app) as address, cli(app, address) as client:
        await unregistered(app, repo)
        item = (await finalize(client))["patch"]["artifact_id"]
        preview = await client.post("runs/delivery/preview", json={"artifact_id": item})
        grant = {"artifact_id": item, "confirm": True, "confirmation": preview.raise_for_status().json()["confirmation"]}
        with repository_lock(repo):
            call = asyncio.create_task(client.post("runs/delivery/apply", json=grant))
            await started(app.state.run_store)
            if change == "expired":
                await asyncio.sleep(.85)
            else:
                with (repo / SOURCE).open("ab") as out:
                    out.write(b"\n")
            assert not call.done()
            before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
        result = await asyncio.wait_for(call, timeout=10)
        assert result.status_code == 409
        assert before == {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
        assert (await client.post("runs/delivery/apply", json=grant)).status_code == 409
        row = await app.state.run_store.read(lambda db: db.execute("SELECT status,result FROM write_grants").fetchone())
        assert tuple(row) == ("settled", change)


async def test_cancelled_wait_does_not_abandon_write_worker(tmp_path):
    repo = dirty_repo(tmp_path / "repo")
    app = local_app(tmp_path, repo)
    async with listen(app) as address, cli(app, address) as client:
        saved, _ = await unregistered(app, repo)
        item = (await finalize(client))["patch"]["artifact_id"]
        actor = app.state.access.authenticate_cli(client.headers["Authorization"])
        assert isinstance(actor, Principal)
        store = app.state.run_store
        artifacts = Artifacts(app.state.managed_service, store, preview_ttl_sec=30)
        review = await artifacts.review(actor, saved.run_id, item)
        with repository_lock(repo):
            task = asyncio.create_task(artifacts.review(actor, saved.run_id, item, confirmation=review["confirmation"]))
            await started(store)
            task.cancel()
            await asyncio.sleep(.03)
            task.cancel()
            await asyncio.sleep(.05)
            assert not task.done()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert await store.read(lambda db: db.execute("SELECT result FROM write_grants").fetchone()[0]) == "written"
        assert all((repo / key).read_bytes() == pair[1] for key, pair in saved.delivery.changes().items())


if __name__ == "__main__":
    asyncio.run(second_server(Path(sys.argv[1])))

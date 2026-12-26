"""真实本机 TCP、发行命令、独立检查点和项目文件。所有在线模型槽均在测试前占用。"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import os
import subprocess
import sys

import httpx
import pytest

from agent_harness.cli import _service_app, build_parser
from agent_harness.config import AgentConfig
from agent_harness.loop.llm import OpenAICompatibleLLMClient
from agent_harness.managed_client import ClientError, ManagedClient, create_body, local_origin
from agent_harness.runtime.budget import BudgetLedger, ModelRequestPool
from agent_harness.schemas import BudgetState
from agent_harness.server import create_app
from tests.test_candidate import TASK
from tests.test_checkpoint_v2 import CFG, TASK as APPROVAL_TASK
from tests.test_delivery_recovery import ROOT, SOURCE, dirty_repo
from tests.test_managed_service import accept, await_approval, checkpoint_at
from tests.test_v2_api import listen, local_app, unregistered


def command(path, *args, **env):
    # 子进程不继承任何服务凭据。仅测试当前检出的程序和显式模型选项。
    base = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "HOME")
            if name in os.environ}
    base.update(PYTHONPATH=str(ROOT / "src"), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1",
                TEMP=str(path), TMP=str(path), TMPDIR=str(path), **env)
    result = subprocess.run([sys.executable, "-m", "agent_harness.cli", "--env-file", str(path / "missing"), *args],
                            cwd=path, env=base, encoding="utf8", capture_output=True, timeout=40)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def parsed(*args):
    return build_parser().parse_args(["managed", *args])


async def execute(client, *args):
    return await asyncio.to_thread(client.execute, parsed(*args))


@pytest.mark.parametrize("address", [
    "http://192.0.2.1", "http://localhost@127.0.0.1", "http://localhost/path", "http://127.0.0.1:80?key",
])
def test_client_rejects_nonlocal_or_ambiguous_urls_before_reading_key(tmp_path, address):
    with pytest.raises(ClientError, match="回环"):
        ManagedClient(address, tmp_path / "not-created")
    assert not list(tmp_path.iterdir())


def test_alias_registration_and_public_requirements(tmp_path):
    assert local_origin("http://localhost:8000/") == "http://127.0.0.1:8000"
    parser = build_parser()
    base = ["--env-file", str(tmp_path / "missing"), "serve", "--managed", "--db-path", str(tmp_path / "host.db")]
    args = [*base, "--repo", f"限流={TASK.repo_path}", "--repo", f"进度条={ROOT / 'benchmarks_real/closeout/18'}"]
    app = _service_app(parser.parse_args(args))
    assert set(app.state.managed_service.repos) == {"限流", "进度条"}
    for bad in (["--host", "0.0.0.0"], ["--repo", f"限流={TASK.repo_path}"], ["--max-steps", "0"]):
        with pytest.raises(ValueError):
            _service_app(parser.parse_args([*args, *bad]))
    reqs = ROOT / "benchmarks_real" / "closeout" / "18" / "requirements.json"
    body = create_body(parsed("create", "--repo", "进度条", "--task", TASK.prompt, "--key", "requirements",
                              "--requirements", str(reqs), "--early-coverage", "--tail-budget", "adaptive",
                              "--completion-hint", "--mode", "dev", "--sandbox", "docker",
                              "--pytest-scope", "requirement_coverage", "--pytest-scope", "review"))
    assert [r["id"] for r in body["closeout"]["requirements"]] == ["iteration", "manual", "partial"]
    assert body["pytest_scopes"] == ["requirement_coverage", "review"] and body["closeout"]["coverage"]
    assert body["closeout"]["budget"] == "adaptive" and body["closeout"]["early_coverage"]
    controlled = ("create", "--repo", "限流", "--task", TASK.prompt, "--key", "controlled",
                  "--mode", "dev", "--sandbox", "docker", "--allow-commands", "--pytest-scope", "submission")
    with pytest.raises(ClientError, match="自测授权"):
        create_body(parsed(*controlled))
    payload = create_body(parsed(*controlled, "--pytest-scope", "self_test"))
    assert payload["auto_approve_pytest"] and payload["pytest_scopes"] == ["submission"]


async def test_model_rates_override_and_unknown_endpoint(tmp_path):
    cfg = AgentConfig()
    assert cfg.model == "deepseek-chat"
    assert cfg.estimate_cost_usd(1_000_000, 1_000_000) == 1.37
    for name, expected in (("deepseek-flash", (0.30, 1.20, 0.006)), ("deepseek-v4-flash", (0.30, 1.20, 0.006)),
                           ("deepseek-v4-pro", (1.32, 3.96, 0.044))):
        current = cfg.with_model(name)
        assert current.estimate_cost_usd(1_000_000, 0) == expected[0]
        assert current.estimate_cost_usd(0, 1_000_000) == expected[1]
        assert current.estimate_cost_usd(1_000_000, 0, 1_000_000) == expected[2]
        report = await asyncio.to_thread(command, tmp_path, "doctor", "--json", DEEPSEEK_MODEL=name)
        profile = next(p for p in report["providers"] if p["provider"] == "deepseek")
        assert profile["price_source"] == "official_peak" and profile["pricing_digest"] == current.pricing_digest
    foreign = await asyncio.to_thread(command, tmp_path, "doctor", "--json", DEEPSEEK_MODEL="deepseek-v4-pro",
                                      DEEPSEEK_BASE_URL="http://127.0.0.1:8000/v1")
    provider = next(p for p in foreign["providers"] if p["provider"] == "deepseek")
    assert provider["pricing_mode"] == "unknown" and provider["price_source"] == "unknown"
    offpeak = await asyncio.to_thread(command, tmp_path, "doctor", "--json", DEEPSEEK_MODEL="deepseek-flash",
                                     DEEPSEEK_INPUT_PRICE_PER_1M="0.15", DEEPSEEK_OUTPUT_PRICE_PER_1M="0.6",
                                     DEEPSEEK_CACHED_INPUT_PRICE_PER_1M="0.003")
    profile = next(p for p in offpeak["providers"] if p["provider"] == "deepseek")
    assert profile["price_source"] == "configured"
    assert profile["pricing_digest"] != cfg.with_model("deepseek-flash").pricing_digest
    upper = cfg.with_model("deepseek-v4-pro").model_copy(update={"max_cost_usd": 4, "max_output_tokens": 512})
    ledger = BudgetLedger(upper, BudgetState())
    entry = await ledger.reserve("main", 1, [{"role": "user", "content": TASK.prompt}], [])
    assert entry.reserve_usd == upper.estimate_cost_usd(upper.input_bound, upper.max_output_tokens)
    with pytest.raises(ValueError, match="计价"):
        BudgetLedger(upper.with_model("deepseek-flash"), BudgetState(), snapshot=ledger.snapshot())
    await ledger.abandon(entry.request_id)
    assert not ledger.budget.physical_requests


async def test_cli_doctor_pairing_http_create_restart_and_cancel(tmp_path):
    pool = ModelRequestPool(1)
    key = tmp_path / ".private" / "owner"
    cfg = AgentConfig(trace_dir=tmp_path / "traces").with_model("deepseek-flash")
    options = dict(base_config=cfg, registered_repos={"limiter": TASK.repo_path}, db_path=tmp_path / "history.db",
                   request_pool=pool, llm_factory=OpenAICompatibleLLMClient, credential_path=key,
                   allowed_models={"deepseek": ["deepseek-v4-pro"]}, poll_interval_sec=.02)
    create = ("create", "--repo", "limiter", "--task", TASK.prompt, "--key", "limiter",
              "--explore-team", "--review-diff", "--model", "deepseek-v4-pro", "--no-lessons")
    app = create_app(**options)
    doctor = await asyncio.to_thread(command, tmp_path, "doctor", "--model", "deepseek-v4-pro", "--json")
    expected = next(p for p in doctor["providers"] if p["provider"] == "deepseek")
    async with pool.slot():
        async with listen(app) as address, httpx.AsyncClient(base_url=address, trust_env=False) as browser:
            pair = await asyncio.to_thread(command, tmp_path, "managed", "--url", address,
                                           "--credential-path", str(key), "pair")
            auth = await browser.post("/api/v2/session", headers={"Origin": address}, json={"code": pair["code"]})
            assert auth.status_code == 200
            with ManagedClient(address, key) as client:
                catalog = await execute(client, "capabilities")
                assert set(p["provider"] for p in catalog["providers"]) == {"deepseek", "qwen", "ark", "siliconflow"}
                deepseek = next(p for p in catalog["providers"] if p["provider"] == "deepseek")
                models = deepseek["model_options"]
                assert models["deepseek-flash"]["collaboration"]["review_diff"]["available"]
                pro = models["deepseek-v4-pro"]
                assert pro["collaboration"]["review_diff"]["reason"] == "cost_limit"
                assert pro["price_source"] == "official_peak" and pro["pricing_digest"] == expected["pricing_digest"]
                with pytest.raises(ClientError) as denied:
                    await execute(client, *create, "--model", "deepseek-chat")
                assert denied.value.status == 422
                first = await execute(client, *create)
                run = first["run_id"]
                assert (await execute(client, *create))["run_id"] == run
                with pytest.raises(ClientError) as conflict:
                    await execute(client, *create, "--max-steps", "15")
                assert conflict.value.status == 409
                effective = first["effective"]
                assert effective["model"] == expected["model"] and effective["price_source"] == "official_peak"
                assert effective["model_source"] == pro["model_source"] == "request"
                assert effective["pricing_digest"] == expected["pricing_digest"] and not effective["enable_lessons"]
                assert effective["explore_team"] and effective["review_diff"]
                assert (await browser.get(f"/api/v2/runs/{run}")).json()["effective"] == effective
                one = await asyncio.to_thread(lambda: list(client.watch(run, limit=1)))
                assert len(one) == 1 and one[0]["seq"] == 1
                async with asyncio.timeout(20):
                    while not app.state.managed_service.checkpoint_path(run).is_file():
                        await asyncio.sleep(.05)
                assert (await execute(client, "status", run))["status"] == "running"
        async with listen(create_app(**options)) as address:
            with ManagedClient(address, key) as client:
                old = await execute(client, "status", run)
                assert old["status"] == "interrupted" and not old["usage"]
                resume = ("resume", run, "--state-version", str(old["state_version"]), "--key", "resume")
                child = await execute(client, *resume)
                assert child["run_id"] != run and child["generation"] == 2
                assert child["run_id"] == (await execute(client, *resume))["run_id"]
                with pytest.raises(ClientError) as stale:
                    await execute(client, "cancel", run, "--state-version", str(old["state_version"]))
                assert stale.value.status == 409
                new_id = child["run_id"]
                await execute(client, "cancel", new_id, "--state-version", str(child["state_version"]))
                events = await asyncio.to_thread(lambda: list(client.watch(new_id)))
                assert events[0]["seq"] == 1 and all(e["run_id"] == new_id for e in events)
                final = await execute(client, "status", new_id)
                assert final["status"] == "cancelled" and not final["usage"] and len(final["attempts"]) == 2
    assert not pool.active


async def test_cli_checks_live_approval_identity_and_stale_decisions(tmp_path):
    app = create_app(base_config=CFG, registered_repos={APPROVAL_TASK.task_id: APPROVAL_TASK.repo_path},
                     db_path=tmp_path / "service.db", llm_factory=OpenAICompatibleLLMClient)
    async with listen(app) as address:
        service = app.state.managed_service
        owner = app.state.access.owner_id
        row = await accept(service, owner)
        run = row["run_id"]
        with ManagedClient(address, app.state.access.credential_path) as client:
            async with checkpoint_at(service, row, timeout=30) as (checkpoint, controller, _):
                async with asyncio.TaskGroup() as group:
                    request = group.create_task(controller.verify_public(1, "submission"))
                    aid, version = await await_approval(service.store, owner, run)
                    decision = ("decide", run, "--approval-id", aid, "--state-version", str(version), "--allow")
                    with pytest.raises(ClientError) as wrong:
                        await execute(client, *decision, "--generation", "2")
                    assert wrong.value.status == 409
                    await execute(client, *decision, "--generation", "1")
                assert request.result().attempts == 1 and not request.result().passed
                assert checkpoint.control_seq == 1
                with pytest.raises(ClientError) as duplicate:
                    await execute(client, *decision, "--generation", "1")
                assert duplicate.value.status == 409


async def test_cli_finalize_download_private_preview_and_apply(tmp_path):
    repo = dirty_repo(tmp_path / "中文 仓库")
    app = local_app(tmp_path, repo)
    async with listen(app) as address:
        saved, receipt = await unregistered(app, repo)
        with ManagedClient(address, app.state.access.credential_path) as client:
            current = await execute(client, "status", saved.run_id)
            assert current["artifact"] is None and "finalize" in current["allowed_actions"]
            result = await execute(client, "finalize", saved.run_id, "--state-version", str(current["state_version"]))
            assert "finalize" not in result["allowed_actions"]
            assert result["changes"]["candidate_digest"] == saved.delivery.candidate_digest
            assert result["changes"]["count"] == 2 and result["changes"]["test_count"] == 0
            for artifact in result["artifacts"]:
                path = tmp_path / ("输出 " + artifact["kind"])
                params = ("download", saved.run_id, "--artifact-id", artifact["artifact_id"], "--out", str(path))
                await execute(client, *params)
                assert sha256(path.read_bytes()).hexdigest() == artifact["sha256"]
                with pytest.raises(FileExistsError):
                    await execute(client, *params)
            patch = next(a for a in result["artifacts"] if a["kind"] == "patch")
            assert patch["sha256"] == receipt.patch_sha256
            params = (saved.run_id, "--artifact-id", patch["artifact_id"])
            before = (repo / SOURCE).read_bytes()
            old = await execute(client, "preview", *params)
            current = await execute(client, "preview", *params)
            assert "confirmation" not in current and not current["written"] and (repo / SOURCE).read_bytes() == before
            with pytest.raises(ClientError) as conflict:
                await execute(client, "apply", *params, "--preview-id", old["preview_id"], "--confirm")
            assert conflict.value.status == 409 and (repo / SOURCE).read_bytes() == before
            apply = ("apply", *params, "--preview-id", current["preview_id"], "--confirm")
            assert (await execute(client, *apply))["written"]
            assert (repo / SOURCE).read_bytes() == saved.delivery.changes()[SOURCE][1]
            assert (await execute(client, "status", saved.run_id))["apply_result"]["result"] == "written"
            with pytest.raises(FileNotFoundError):
                await execute(client, *apply)


async def test_cli_expired_ticket_and_local_edit_leave_patch_downloadable(tmp_path):
    repo = dirty_repo(tmp_path / "独立仓库")
    target = repo / SOURCE
    before = target.read_bytes()
    app = local_app(tmp_path, repo, preview_ttl_sec=.2)
    async with listen(app) as address:
        saved, receipt = await unregistered(app, repo)
        with ManagedClient(address, app.state.access.credential_path) as client:
            current = await execute(client, "status", saved.run_id)
            result = await execute(client, "finalize", saved.run_id, "--state-version", str(current["state_version"]))
            patch = next(a for a in result["artifacts"] if a["kind"] == "patch")
            params = (saved.run_id, "--artifact-id", patch["artifact_id"])
            expired = await execute(client, "preview", *params)
            await asyncio.sleep(.3)
            with pytest.raises(ClientError, match="已过期"):
                await execute(client, "apply", *params, "--preview-id", expired["preview_id"], "--confirm")
            assert target.read_bytes() == before
    app = local_app(tmp_path, repo)
    async with listen(app) as address:
        with ManagedClient(address, app.state.access.credential_path) as client:
            fresh = await execute(client, "preview", *params)
            target.write_bytes(before + b"\n")
            with pytest.raises(ClientError) as conflict:
                await execute(client, "apply", *params, "--preview-id", fresh["preview_id"], "--confirm")
            assert conflict.value.status == 409 and target.read_bytes() == before + b"\n"
            assert (await execute(client, "status", saved.run_id))["apply_result"]["result"] == "drift"
            destination = tmp_path / "保留的补丁"
            await execute(client, "download", *params, "--out", str(destination))
            assert sha256(destination.read_bytes()).hexdigest() == receipt.patch_sha256

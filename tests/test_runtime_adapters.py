"""真实请求、原有题库和已经释放的工作副本，覆盖装配器的入口边界。"""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_harness.config import AgentConfig, SandboxMode
from agent_harness.evals.runner import (
    BenchmarkTask, EvalReport, TrialResult, load_benchmark_tasks, run_eval_suite,
)
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.server.app import RunStreamRequest, build_web_spec, create_app


ROOT = Path(__file__).resolve().parents[1] / "benchmarks"


@pytest.fixture(scope="module")
def task() -> BenchmarkTask:
    return next(t for t in load_benchmark_tasks(ROOT) if t.task_id == "task_01_rate_limiter")


@pytest.mark.parametrize(("configured", "effective"), [(6, 6), (200, 50)])
def test_web_defaults_respect_both_service_and_protocol_limits(task, tmp_path, configured, effective):
    cfg = AgentConfig(max_steps=configured, trace_dir=tmp_path)
    req = RunStreamRequest(repo_path=str(task.repo_path), task=task.prompt)
    spec = build_web_spec(req, config=cfg, repo_dir=task.repo_path, run_id=task.task_id)
    app = create_app(base_config=cfg, allowed_repo_roots=[ROOT], db_path=tmp_path / "runs.db")
    with TestClient(app) as client:
        caps = client.get("/health").raise_for_status().json()["capabilities"]
        assert caps["max_steps"] == spec.config.max_steps == effective
        assert caps["sandbox_modes"] == ["local", "docker"]
        assert caps["benchmarks_present"] is True
        assert set(caps) == {"providers", "sandbox_modes", "max_steps", "benchmarks_present"}
        at_limit = client.post("/api/v1/runs/stream", json=req.model_dump() | {"max_steps": effective})
        assert at_limit.status_code == 400 and "API Key" in at_limit.json()["detail"]
        exceeded = client.post("/api/v1/runs/stream", json=req.model_dump() | {"max_steps": effective + 1})
        assert exceeded.status_code == (400 if effective == 6 else 422)
        assert "max_steps" in exceeded.text and "API Key" not in exceeded.text
        forbidden = client.post("/api/v1/runs/stream", json=req.model_dump() | {"mode": "dev"})
        assert forbidden.status_code == 422
        assert client.get("/api/v1/runs").json() == [] and not app.state.active_tasks


def test_web_docker_is_a_requirement_even_before_key_validation(task, tmp_path):
    cfg = AgentConfig(sandbox_mode=SandboxMode.DOCKER, trace_dir=tmp_path)
    app = create_app(base_config=cfg, allowed_repo_roots=[ROOT], db_path=tmp_path / "runs.db")
    with TestClient(app) as client:
        assert client.get("/health").json()["capabilities"]["sandbox_modes"] == ["docker"]
        resp = client.post("/api/v1/runs/stream", json={
            "repo_path": str(task.repo_path), "task": task.prompt, "sandbox_mode": "local",
        })
        assert resp.status_code == 400 and "要求使用 Docker" in resp.json()["detail"]
        assert client.get("/api/v1/runs").json() == [] and not app.state.active_tasks


def test_web_invalid_config_does_not_echo_internal_settings(task, tmp_path):
    cfg = AgentConfig(trace_dir=tmp_path).model_copy(update={"max_cost_usd": float("inf")})
    app = create_app(base_config=cfg, allowed_repo_roots=[ROOT], db_path=tmp_path / "runs.db")
    with TestClient(app) as client:
        resp = client.post("/api/v1/runs/stream", json={"repo_path": str(task.repo_path), "task": task.prompt})
        assert resp.status_code == 400
        assert "配置无效" in resp.json()["detail"]
        assert all(value not in resp.text for value in (tmp_path.name, cfg.base_url, "api_key"))


async def test_expired_workspace_keeps_trial_ids_and_records_failures(task, tmp_path):
    with SandboxWorkspace(task.repo_path) as temporary:
        scheduled = BenchmarkTask.model_validate({**task.model_dump(), "repo_path": temporary.root})
    assert not scheduled.repo_path.exists()

    report = await run_eval_suite(
        config=AgentConfig(), tasks=[scheduled], repeats=1, ab_masking=True, output_dir=tmp_path,
    )
    directory = Path(report.output_dir)
    assert EvalReport.model_validate_json((directory / "report.json").read_text(encoding="utf-8")) == report
    persisted = [
        TrialResult.model_validate_json(line)
        for line in (directory / "trials.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert persisted == report.trials
    assert [trial.run_id for trial in persisted] == [
        f"{report.eval_id}-{variant}-{task.task_id}-t1" for variant in ("masking_off", "masking_on")
    ]
    for trial in persisted:
        assert trial.verifier_reason == "trial_exception"
        assert trial.stop_reason == "error" and trial.total_tokens == 0
        assert trial.error and "SandboxInitError" in trial.error
        assert not trial.passed and trial.hidden_passed is None
        assert not trial.trace_path and not trial.patch_path
    assert all(v.total_trials == 1 and v.pass_at_1 == 0 for v in report.variants)

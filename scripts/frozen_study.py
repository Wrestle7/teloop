"""固定清单的两阶段对照。预检和零发送预演均不读取密钥，正式批次须二次确认。"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from pydantic import SecretStr

from agent_harness.config import AgentConfig
from agent_harness.evals.runner import BenchmarkTask, TrialResult, run_single_trial
from agent_harness.loop import OpenAICompatibleLLMClient
from agent_harness.runtime.budget import ModelRequestPool
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.tools.development import create_exclusive
from agent_harness.trace import read_trace
from scripts import blind_suite
from scripts.frozen_protocol import (
    ARMS, PURPOSES, archive, check_specs, checked_tree, config_for, expected_runtime, host, make_plan, materialize,
    source_digest, validate_plan,
)
from scripts.real_suite import ROOT
from scripts.study_report import require


class TrialEvidenceError(ValueError):
    """供离线评分区分未开始的分配与已开始但证据不全的分配。"""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _path(run: Path, rel: str) -> Path:
    path = run.absolute() / rel
    require(path.resolve() == path and path.is_relative_to(run.absolute()), "运行路径被重定向")
    return path


def _save(run: Path, rel: str, value: dict) -> None:
    data = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False).encode()
    target = _path(run, rel)
    if os.name != "nt":
        create_exclusive(target, data)
        return
    # Windows 的 rename 在目标存在时拒绝覆盖。先将完整数据写到批次根目录，
    # 避免中断残件被当成原始试次，也兼容限制硬链接的宿主。
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=run, prefix=".batch-pending-", delete=False) as file:
        staged = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            staged.rename(target)
        finally:
            file.close()
            staged.unlink(missing_ok=True)


def _unique(pairs: list[tuple]) -> dict:
    result = dict(pairs)
    require(len(result) == len(pairs), "批次记录含重复字段")
    return result


def _load(run: Path, rel: str) -> dict:
    data = json.loads(_path(run, rel).read_bytes(), object_pairs_hook=_unique)
    require(isinstance(data, dict), "批次记录格式错误")
    return data


def _time() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_batch(run: Path, suite: Path, *, mode: str, purpose: str = "preflight",
                 candidate: str | None = None) -> dict:
    run, suite = run.absolute(), suite.absolute()
    require(not run.exists() and run.resolve() == run and not run.is_relative_to(suite)
            and not suite.is_relative_to(run), "请指定与套件分离且尚不存在的新目录")
    plan = make_plan(run, suite, mode, purpose, candidate, "frozen-" + uuid4().hex[:16])
    validate_plan(plan)
    run.mkdir(parents=True, mode=0o700)
    _save(run, "plan.json", plan)
    return plan


def _execution(plan: dict, count: int) -> dict:
    require(type(count) is int and 1 <= count <= len(plan["assignments"])
            and (plan["purpose"] == "smoke" or (
                plan["purpose"] == "experiment" and count == len(plan["assignments"]))),
            "只有预演可以截取前 N 份，预检不能启动")
    return dict(protocol_digest=plan["protocol_digest"], count=count, purpose=plan["purpose"],
                approved_budget_usd=plan["budget_usd"] if plan["purpose"] == "experiment" else 0)


def _check_index(run: Path, plan: dict) -> None:
    execution = _path(run, "execution.json")
    assigned = []
    if execution.exists():
        info = _load(run, "execution.json")
        require(info == _execution(plan, info.get("count")), "执行范围或批次确认与冻结计划不一致")
        assigned = [job["run_id"] + ".json" for job in plan["assignments"][:info["count"]]]
    for name in ("attempts", "trials", "receipts"):
        folder = _path(run, name)
        if folder.exists():
            files = list(folder.iterdir())
            require(all(p.name in assigned and p.is_file() and p.resolve() == p for p in files),
                    f"{name} 存在未分配或来源不明的文件")
            if name == "attempts":
                require({p.name for p in files} == set(assigned[:len(files)]), "启动次序存在跳号或缺失的登记")
    if not assigned:
        require(not _path(run, "traces").exists(), "未确认的批次不能带有轨迹")


def load_plan(run: Path) -> dict:
    """从已发布归档反推分配，核对本批次的试次索引。"""
    plan = _load(run, "plan.json")
    validate_plan(plan)
    _check_index(run, plan)
    return plan


def load_batch(run: Path, suite: Path) -> tuple[dict, dict[str, BenchmarkTask]]:
    """按摘要重定位既有材料。不读取凭据，不要求原来的宿主机器或 Docker 在线。"""
    plan = load_plan(run)
    tasks, trees = materialize(suite, archive(plan["mode"]))
    for key, digests in trees.items():
        require(all(plan["tasks"][key][name] == value for name, value in digests.items()),
                f"{key} 当前套件与批次字节不一致")
    return plan, tasks


def _name(folder: str, job: dict) -> str:
    return f"{folder}/{job['run_id']}.json"


def _trial_paths(run_id: str) -> tuple[str, str]:
    return f"traces/{run_id}.jsonl", f"traces/patches/{run_id}.patch"


def _relative(run: Path, trial: TrialResult) -> TrialResult:
    update = {}
    for name, rel in zip(("trace_path", "patch_path"), _trial_paths(trial.run_id), strict=True):
        path = getattr(trial, name)
        if path is not None:
            require(Path(path).absolute() == _path(run, rel), "运行器返回的路径与分配不符")
            update[name] = rel
    return trial.model_copy(update=update)


def _files(run: Path, job: dict, trial: TrialResult | None) -> dict[str, str]:
    """从固有位置构造证据清单，不把归档中的路径直接当作本地读取参数。"""
    run_id = job["run_id"]
    trace, patch = _trial_paths(run_id)
    result = {}

    def include(rel: str, required: str | None = None):
        path = _path(run, rel)
        if path.is_file():
            result[rel] = sha256(path.read_bytes()).hexdigest()
        elif required:
            raise TrialEvidenceError(required)

    include(_name("attempts", job), "evidence_mismatch")
    include(_name("trials", job), "missing_trial" if trial else None)
    include(trace, "missing_trace" if trial and trial.trace_path else None)
    for node in ("explorer", "explore_a", "explore_b", "review"):
        include(f"traces/exploration/{run_id}-{node}.jsonl")
    if trial and trial.patch_path:
        include(patch, "missing_patch")
        include(patch + ".json", "missing_manifest")
        delivery_id = _load(run, patch + ".json")["delivery_id"]
        require(re.fullmatch("[a-f0-9]{64}", delivery_id), "交付编号不符")
        folder = f"traces/deliveries/{delivery_id}"
        include(folder + "/changes.patch", "missing_patch")
        include(folder + "/changes.patch.json", "missing_manifest")
        include(f"traces/deliveries/.index/{delivery_id}.json", "missing_manifest")
        require(result[patch] == result[folder + "/changes.patch"]
                and result[patch + ".json"] == result[folder + "/changes.patch.json"], "交付与兼容副本不一致")
    else:
        include(patch)
        include(patch + ".json")
    return result


def _receipt(run: Path, plan: dict, job: dict, status: str, trial: TrialResult | None = None) -> None:
    _save(run, _name("receipts", job), dict(
        run_id=job["run_id"], protocol_digest=plan["protocol_digest"], status=status, finished_at=_time(),
        files=_files(run, job, trial),
    ))


def _read_trial(run: Path, plan: dict, job: dict) -> TrialResult | None:
    require(job in plan["assignments"], "未登记的分配")
    attempt, receipt, original = (_name(name, job) for name in ("attempts", "receipts", "trials"))
    trace, patch = _trial_paths(job["run_id"])
    if not _path(run, attempt).exists():
        require(not any(_path(run, name).exists() for name in (receipt, original, trace, patch, patch + ".json")),
                "未登记的试次原件")
        return None
    execution = _load(run, "execution.json")
    require(execution == _execution(plan, execution["count"]) and job in plan["assignments"][:execution["count"]],
            "试次不在确认范围内")
    started = _load(run, attempt)
    require(started["protocol_digest"] == plan["protocol_digest"] and started["assignment"] == job, "尝试编号不符")
    if not _path(run, receipt).exists():
        raise TrialEvidenceError("interrupted")
    proof = _load(run, receipt)
    require(proof["protocol_digest"] == plan["protocol_digest"] and proof["run_id"] == job["run_id"],
            "回执与批次、试次不一致")
    if proof["status"] in ("interrupted", "timeout"):
        require(proof["files"] == _files(run, job, None), "未完成的原始证据已改变")
        raise TrialEvidenceError(proof["status"])
    require(proof["status"] == "recorded", "未知试次状态")
    if not _path(run, original).is_file():
        raise TrialEvidenceError("missing_trial")
    raw = _load(run, original)
    trial = TrialResult.model_validate(raw)
    require(manifest_digest(trial.model_dump(mode="json")) == manifest_digest(raw), "试次原件缺少字段或类型不符")
    require(trial.eval_id == plan["eval_id"] and all(getattr(trial, k) == job[k] for k in (
        "task_id", "run_id", "variant", "trial_index")) and trial.trace_path in (trace, None)
        and trial.patch_path in (patch, None), "试次身份或原件路径不符")
    observed = _files(run, job, trial)
    for name in proof["files"].keys() - observed.keys():
        if name.endswith(".jsonl"):
            raise TrialEvidenceError("missing_trace")
    require(proof["files"] == observed, "试次原件或轨迹与回执不一致")
    if trial.trace_path:
        starts = [e for e in read_trace(_path(run, trace)) if e.event_type == "run_started"]
        expected = expected_runtime(plan, job)
        require(len(starts) == 1 and starts[0].run_id == trial.run_id
                and manifest_digest(starts[0].payload["runtime"]) == manifest_digest(expected),
                "实际运行配置与计划不一致")
    else:
        require(trial.stop_reason == "error", "非异常试次缺少轨迹")
    return trial


def read_trial(run: Path, plan: dict, assignment: dict) -> TrialResult | None:
    """仅未启动时返回 None。原件缺失、损坏、预算异常和中断不得转换成零用量。"""
    try:
        return _read_trial(run, plan, assignment)
    except TrialEvidenceError:
        raise
    except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        raise TrialEvidenceError("evidence_mismatch") from exc


def _credential(cfg: AgentConfig) -> AgentConfig:
    profile = cfg.active_profile.model_copy(update={"api_key": SecretStr(os.environ.get("DEEPSEEK_API_KEY", "").strip())})
    require(profile.has_api_key, "正式批次缺少进程环境中的 DEEPSEEK_API_KEY")
    return cfg.model_copy(update={"profiles": {cfg.provider: profile}})


def _guard(run: Path, plan: dict, task: BenchmarkTask) -> None:
    require(_load(run, "plan.json") == plan and source_digest() == plan["source_digest"] and host() == plan["host"],
            "计划、程序或宿主依赖已改变，停止派发")
    require(manifest_digest(checked_tree(task.repo_path, hidden=True)) == plan["tasks"][task.task_id]["tree_digest"],
            "本次任务的原始材料已改变，停止派发")


def _check_result(run: Path, plan: dict, job: dict, trial: TrialResult) -> None:
    budget = trial.budget
    require(budget is not None and budget.physical_requests_complete and not budget.unknown_requests
            and not budget.unpriced_requests and not budget.reserved_cost_usd and not budget.missing_usage_requests
            and budget.steps_used <= plan["max_steps"] and budget.physical_requests <= plan["max_requests"]
            and budget.total_cost_usd <= plan["max_cost_usd"], "用量不完整、超出上限或存在未知请求，停止派发")
    require(trial.stop_reason != "error" and not trial.patch_error, "试次或交付异常，停止派发")
    item = plan["tasks"][job["task_id"]]
    require(trial.baseline_digest == item["baseline_digest"] and trial.hidden_digest == item["hidden_digest"],
            "试次基线或隐藏检查版本漂移")
    if plan["purpose"] == "smoke":
        require(not budget.physical_requests and not budget.total_cost_usd and not budget.total_tokens
                and trial.stop_reason == "max_cost" and trial.limit_reason == "cost_limit"
                and trial.verifier_reason == "pytest_failed" and not trial.patch_path, "预演未复现零发送及独立公开失败")
    else:
        events = read_trace(_path(run, trial.trace_path))
        models = [e.payload["usage"].get("served_model") for e in events if e.event_type == "request_settled"]
        require(models and all(m in (plan["model"], *plan["model_aliases"]) for m in models),
                "模型返回身份缺失或偏离冻结范围，停止派发")


async def execute_batch(run: Path, suite: Path, *, first: int | None = None, confirm: str | None = None,
                        budget_usd: Decimal | float | None = None) -> None:
    run = run.absolute()
    plan, tasks = load_batch(run, suite)
    purpose = plan["purpose"]
    jobs = plan["assignments"]
    activation = _execution(plan, len(jobs) if first is None else first)
    if purpose == "experiment":
        require(first is None and confirm == plan["protocol_digest"] and budget_usd is not None
                and Decimal(str(budget_usd)) == Decimal(str(plan["budget_usd"])), "请确认原计划摘要和精确的批次预算上界")
        require(all((ROOT / "scripts" / name).is_file() for name in ("frozen_score.py", "frozen_report.py")),
                "正式对照需要冻结评分和统计程序")
    else:
        require(confirm is None and budget_usd is None, "零发送预演不接受付费确认")
    require(plan["source_digest"] == source_digest() and plan["host"] == host()
            and plan["run_path_digest"] == sha256(str(run.resolve()).encode()).hexdigest(),
            "程序、宿主环境变化或计划已迁移，只允许离线复核")
    require({p.name for p in run.iterdir()} == {"plan.json"}, "批次已经启动或目录含额外文件，禁止重复派发")
    check_specs(plan, tasks, run)
    blind_suite.environment()
    _guard(run, plan, tasks[jobs[0]["task_id"]])
    configs = {arm: config_for(arm, purpose, run / "traces") for arm in plan["arms"]}
    if purpose == "experiment":
        configs = {arm: _credential(cfg) for arm, cfg in configs.items()}
    # 原子独占且永久保留。并发启动只允许一方取得执行权，强退或未决请求均不自动重试。
    _save(run, "execution.json", activation)
    pool = ModelRequestPool(plan["request_concurrency"])
    for number, job in enumerate(jobs[:activation["count"]], 1):
        task = tasks[job["task_id"]]
        _guard(run, plan, task)
        require(_load(run, "execution.json") == activation and not any(
            _path(run, rel).exists() for rel in (*_trial_paths(job["run_id"]), _name("receipts", job), _name("trials", job))
        ), "执行声明已改变或分配已有原件，禁止重复派发")
        _save(run, _name("attempts", job), dict(protocol_digest=plan["protocol_digest"],
                                                assignment=job, started_at=_time()))

        def check_copy(folder: Path):
            require(manifest_digest(checked_tree(folder)) == plan["tasks"][task.task_id]["baseline_digest"],
                    "实际工作副本与冻结公开基线不一致")

        try:
            async with asyncio.timeout(plan["trial_timeout_sec"]):
                trial = await run_single_trial(
                    eval_id=plan["eval_id"], variant=job["variant"], trial_index=job["trial_index"],
                    config=configs[job["variant"]], task=task, request_pool=pool, on_sandbox_created=check_copy,
                    llm_factory=partial(OpenAICompatibleLLMClient, request_timeout_sec=plan["request_timeout_sec"]),
                )
        except TimeoutError:
            _receipt(run, plan, job, "timeout")
            raise
        except BaseException:
            _receipt(run, plan, job, "interrupted")
            raise
        trial = _relative(run, trial)
        _save(run, _name("trials", job), trial.model_dump(mode="json"))
        _receipt(run, plan, job, "recorded", trial)
        _guard(run, plan, task)
        require(read_trial(run, plan, job) == trial, "试次回读与原件不一致")
        _check_result(run, plan, job, trial)
        print(number, job["run_id"], trial.stop_reason, trial.limit_reason, trial.verifier_reason, flush=True)
    load_batch(run, suite)


async def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("preflight", "逐一构造全部 RunSpec 并核对冻结材料，不启动容器"),
        ("smoke", "预算拦截的零发送真实运行，默认执行完整清单"),
        ("experiment", "仅冻结待确认的正式付费计划，不发请求"),
        ("execute", "再次核实环境和预算，启动已确认的正式计划"),
    ):
        action = actions.add_parser(name, help=help_text)
        action.add_argument("--suite", type=Path, required=True, help="包含 suite.json、suite/ 的完整装配目录")
        action.add_argument("--run", type=Path, required=True, help="runs 或 .tmp_sandbox 下的独立批次目录")
        if name in PURPOSES:
            action.add_argument("--mode", choices=("diagnostic", "blind"), required=True)
            action.add_argument("--candidate", choices=ARMS, help="盲测必须指定候选，诊断不得指定")
        if name == "smoke":
            action.add_argument("--first", type=int, help="只执行全量清单的前 N 个分配")
        if name == "execute":
            action.add_argument("--confirm", required=True)
            action.add_argument("--budget-usd", required=True, type=Decimal)
    args = parser.parse_args(argv)
    run = args.run.absolute()
    if not any((ROOT / folder) in run.resolve().parents for folder in ("runs", ".tmp_sandbox")):
        parser.error("批次输出须在项目 runs 或 .tmp_sandbox 下")
    if args.action == "execute":
        await execute_batch(run, args.suite, confirm=args.confirm, budget_usd=args.budget_usd)
        return
    plan = create_batch(run, args.suite, mode=args.mode, purpose=args.action, candidate=args.candidate)
    print(json.dumps(dict(purpose=plan["purpose"], count=len(plan["assignments"]), arms=plan["arms"],
                          protocol_digest=plan["protocol_digest"], request_ceiling=plan["request_ceiling"],
                          budget_usd=plan["budget_usd"]), ensure_ascii=False), flush=True)
    if args.action == "smoke":
        await execute_batch(run, args.suite, first=args.first)

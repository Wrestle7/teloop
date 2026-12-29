"""离线冻结 dev30 的公开输入和评测条件。可选 --reference 核对旧登记与首轮请求。"""
from __future__ import annotations

import argparse
import asyncio
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile

import httpx

import agent_harness
from agent_harness.config import AgentConfig
from agent_harness.context import ContextManager
from agent_harness.evals.runner import BenchmarkTask, build_trial_spec, load_benchmark_tasks
from agent_harness.loop.completion import CompletionController
from agent_harness.loop.engine import initial_context
from agent_harness.loop.llm import completion_options
from agent_harness.runtime.budget import _payload
from agent_harness.runtime.executor import open_run
from agent_harness.runtime.spec import validated_config
from agent_harness.sandbox.candidate import tree_hashes
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.schemas import BudgetState
from agent_harness.trace import JsonlTraceWriter


ROOT = Path(__file__).resolve().parents[1]
TASKS_ROOT = ROOT / "benchmarks_general/v1/tasks"
WORK = ROOT / ".tmp_sandbox/orchestration/runner"
DEV_MODEL = "deepseek-flash"
DEV_IMAGE = "sha256:1d7343d1f50c34ff098d20413db6addbbcdd36730874da96032b86f22350f99e"
DEV_PRICING_DIGEST = "67c3192328d85cd4db24fd56d36caf0503015ded72e4d22072fd2096e9d88131"
DEV_TASKS_DIGEST = "4ead179e612b7eee0f8c379225503dca0e8ff66245799c32079a93a014667ae0"
DEV_CONFIG_DIGEST = "e7259c5caef1d1d86fe1abed6fd582f269e69a757394e8aac0f684559403b367"
REGISTRATION_DIGEST = "64e01d0298ab1335b9e61c17431f284540dee98fc48f20c31fec1f7d6378c5a3"
LIVE_DIGEST = "4c058dc9180a909c28da3e7168e998e039d2e51e82e780c24ec305a55eada8ed"
SCHEDULE = tuple(name for i in range(1, 7) for name in (
    f"task_g{i:02}", f"task_g{i+12:02}", f"task_c{i:02}", f"task_g{i+6:02}", f"task_g{i+18:02}",
))
ENTRYPOINTS = (
    "config.py", "evals/runner.py", "runtime/spec.py", "runtime/executor.py", "runtime/budget.py",
    "loop/engine.py", "loop/llm.py", "context/manager.py", "tools/registry.py", "tools/builtin.py",
    "closeout.py", "loop/completion.py", "loop/coverage.py", "loop/verifier.py",
    "sandbox/candidate.py", "sandbox/patch.py", "sandbox/workspace.py",
)


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def dev_config(trace_dir: Path, *, base: AgentConfig | None = None) -> AgentConfig:
    """与原登记共用显式覆盖项。默认配置无密钥，不读取环境或 .env。"""
    raw = (base or AgentConfig()).with_provider("deepseek").with_model(DEV_MODEL)
    return validated_config(raw, dict(
        temperature=0.0, max_requests=10, max_steps=20, max_output_tokens=1536,
        max_cost_usd=min(0.05, raw.max_cost_usd), input_token_upper_bound=65536,
        enable_memory=False, enable_lessons=False, enable_observation_masking=True,
        explore=False, explore_evidence=False, explore_team=False, review_diff=False,
        skills=False, match_skills=False, retrieval="off", closeout={"coverage": True},
        sandbox_mode="docker", trace_dir=trace_dir,
    ))


def verify_config(cfg: AgentConfig) -> None:
    """核对无凭据的评测条件。调用方独立确认真实运行权限和密钥。"""
    require(cfg.provider.value == "deepseek" and cfg.model == DEV_MODEL
            and cfg.base_url.rstrip("/") in {"https://api.deepseek.com", "https://api.deepseek.com/v1"},
            "模型或服务地址不符")
    config = cfg.model_dump(mode="json", exclude={"profiles", "trace_dir", "memory_file"})
    require(manifest_digest(config) == DEV_CONFIG_DIGEST, "运行配置偏离 dev30 登记")
    require(cfg.pricing_mode == "priced" and cfg.pricing_digest == DEV_PRICING_DIGEST, "费率偏离 dev30 登记")


def public_tasks() -> dict[str, BenchmarkTask]:
    """先核对目录边界，再调用原生加载器，拒绝额外任务或重定向。"""
    require(TASKS_ROOT.resolve() == TASKS_ROOT, "公开任务根目录重定向")
    names = {p.name for p in TASKS_ROOT.iterdir() if p.name.startswith("task_")}
    require(names == set(SCHEDULE), "公开开发集目录清单不符")
    for name in SCHEDULE:
        meta = TASKS_ROOT / name / "task.json"
        require(meta.resolve() == meta and meta.is_file(), f"{name} 题面路径不符")
    tasks = {t.task_id: t for t in load_benchmark_tasks(TASKS_ROOT)}
    require(set(tasks) == names and len({t.prompt for t in tasks.values()}) == len(names), "题号或题面重复")
    for name, task in tasks.items():
        require(task.repo_path == TASKS_ROOT / name and task.difficulty == "hard", f"{name} 任务元数据不符")
    return tasks


def task_evidence(task: BenchmarkTask) -> dict:
    """使用与生产副本相同的源目录排除规则。"""
    visible = tree_hashes(task.repo_path, source=True)
    require({"task.json", "acceptance/test_public.py"} <= visible.keys(), "缺少公开题面或公开验收")
    return dict(baseline=manifest_digest(visible), files=len(visible), prompt=sha256(task.prompt.encode()).hexdigest())


def checked_tasks() -> dict[str, BenchmarkTask]:
    """用于严格对照，逐字节绑定实际拷入沙盒的公开文件，包括换行符。"""
    tasks = public_tasks()
    evidence = {name: task_evidence(task) for name, task in tasks.items()}
    require(manifest_digest(evidence) == DEV_TASKS_DIGEST, "公开输入与 dev30 登记不符，请检查文件和换行符")
    return tasks


def git(*args: str) -> str:
    return subprocess.check_output(["git", "--no-optional-locks", *args], cwd=ROOT, timeout=20).decode().strip()


def repository_state() -> tuple[str | None, bool | None]:
    """发行目录可能嵌在另一个工作树中，只有项目自身的 Git 元数据才可作证。"""
    if not (ROOT / ".git").exists() or not shutil.which("git"):
        return None, None
    if Path(git("rev-parse", "--show-toplevel")).resolve() != ROOT:
        return None, None
    head = git("rev-parse", "--revs-only", "HEAD") or None
    clean = not git("status", "--porcelain", "--", "src/agent_harness", "pyproject.toml")
    return head, clean


def source(commit: str) -> dict[str, str]:
    objects = git("rev-parse", *(f"{commit}:src/agent_harness/{p}" for p in ENTRYPOINTS))
    return dict(zip(ENTRYPOINTS, objects.splitlines(), strict=True))


def wire_fingerprint(cfg: AgentConfig, messages: list, tools: list) -> dict:
    # 按历史 SDK 的字段次序构造本地 HTTP 消息，仅比对字节。没有客户端、请求头凭据或发送动作。
    options = completion_options(cfg, cfg.max_output_tokens)
    extra = options.pop("extra_body", {})
    require(options == {"max_tokens": 1536} and extra == {"thinking": {"type": "disabled"}},
            "生成参数偏离 dev30 登记")
    body = dict(messages=messages, model=cfg.model, **options, temperature=cfg.temperature, tools=tools, **extra)
    content = httpx.Request("POST", cfg.base_url.rstrip("/") + "/chat/completions", json=body).content
    return {"bytes": len(content), "sha256": sha256(content).hexdigest()}


async def first_request(task: BenchmarkTask, cfg: AgentConfig, baseline: str, work: Path) -> tuple[dict, dict]:
    verify_config(cfg)
    require(task.task_id in SCHEDULE and task.repo_path == TASKS_ROOT / task.task_id, "任务未绑定到公开开发集")
    spec = build_trial_spec(config=cfg, task=task, run_id=task.task_id, use_mcp=False)
    require(spec.source == "eval" and not (spec.use_mcp or spec.development or spec.allow_commands
            or spec.mcp_servers or spec.config.enable_memory), "评测隔离条件不符")
    async with open_run(spec, work_parent=work) as session:
        require(manifest_digest(tree_hashes(session.sandbox.root)) == baseline, "副本与公开输入不一致")
        config = spec.config
        runtime = session.effective_config()
        # binding_digest 含机器路径，不能作为跨机器比较条件。
        runtime.pop("binding_digest")
        messages, tools, _, _, _ = await initial_context(config, task.prompt, session.registry, session.memory_bundle)
        bare_digest = _payload(messages, tools)[0]
        board = CompletionController(
            config, task.prompt, session.sandbox, session.verifier, session.policy, JsonlTraceWriter(work, task.task_id),
        ).before_request(1, BudgetState())
        first = ContextManager().prepare_messages_for_llm(messages, live_plan_board=board).messages
        require(len(first) == 2 and first[0]["role"] == "system" and board.startswith("【需求核对")
                and first[1] == {"role": "user", "content": task.prompt + "\n\n---\n" + board},
                f"{task.task_id} 首轮消息包含预期外内容")
        item = dict(
            requirements=runtime["requirements_digest"], requirements_count=runtime["requirements_count"],
            runtime=manifest_digest(runtime), tools=manifest_digest({"tools": tools}),
            bare_digest=bare_digest, input_digest=_payload(first, tools)[0], wire=wire_fingerprint(config, first, tools),
        )
        return item, runtime


def compare_reference(reference: Path, current: dict) -> dict:
    """只读旧登记、首轮请求前缀和出站摘要，不导入或执行历史脚本。"""
    reg = json.loads((reference / "dev30-registration-v2.json").read_bytes())
    require(manifest_digest(reg) == REGISTRATION_DIGEST, "历史登记不符")
    require(sha256((reference / "live.py").read_bytes()).hexdigest() == LIVE_DIGEST, "历史运行脚本不符")
    for key in ("provider", "model", "config", "pricing", "schedule", "repeats", "concurrency", "tasks"):
        require(reg[key] == current[key], f"与原登记不符的字段为 {key}")
    require(reg["image"] == DEV_IMAGE, "历史镜像标识不符")
    folder = reference / reg["eval_id"]
    outbound = {}
    with (folder / "outbound.jsonl").open(encoding="utf-8") as stream:
        for row in map(json.loads, stream):
            key = row["item"]
            if key.endswith("-1"):
                require(key not in outbound, "存在重复首轮出站摘要")
                outbound[key] = {k: row[k] for k in ("bytes", "sha256")}
    require(set(outbound) == {f"{name}-1" for name in SCHEDULE}, "首轮出站题目集合不符")
    for name, item in current["first_requests"].items():
        run_id = f"{reg['eval_id']}-masking_on-{name}-t1"
        with (folder / "traces" / f"{run_id}.jsonl").open(encoding="utf-8") as stream:
            rows = map(json.loads, stream)
            start = next(rows)
            require(start["event_type"] == "run_started" and start["run_id"] == run_id, f"{name} 轨迹不符")
            runtime = start["payload"]["runtime"]
            runtime.pop("binding_digest")
            require(manifest_digest(runtime) == item["runtime"], f"{name} 有效配置不同")
            for event in rows:
                require(event["run_id"] == run_id and event["event_type"] not in {"request_sent", "llm_response"},
                        f"{name} 首轮预占顺序不符")
                if event["event_type"] == "request_reserved":
                    payload = event["payload"]
                    require(payload["input_digest"] == item["input_digest"] and payload["node"] == "main"
                            and payload["pricing_digest"] == reg["pricing"] and event["step"] == 1
                            and payload["output_limit"] == reg["config"]["max_output_tokens"]
                            and payload["input_bound"] == reg["config"]["input_token_upper_bound"],
                            f"{name} 首轮输入或预算不符")
                    break
            else:
                raise ValueError(f"{name} 缺少首轮预占")
        require(outbound[f"{name}-1"] == item["wire"], f"{name} 首轮出站字节摘要不同")
    before = source(reg["commit"])
    return dict(commit=reg["commit"], registration=REGISTRATION_DIGEST, live_script=LIVE_DIGEST,
                entrypoints=before, changed_entrypoints=[k for k in before if before[k] != current["entrypoints"][k]],
                matched_first_requests=len(outbound))


async def build_manifest(reference: Path | None = None) -> dict:
    require(Path(agent_harness.__file__).resolve().parent == ROOT / "src/agent_harness", "请从当前项目 src 导入")
    head, clean = repository_state()
    if reference is not None:
        require(head is not None, "严格历史对照需要本仓库的 Git 提交及原登记历史")
        require(clean is True, "严格历史对照要求评测源码无未提交变更")
    commit = head if clean else None
    tasks = public_tasks()
    evidence = {name: task_evidence(tasks[name]) for name in SCHEDULE}
    cfg = dev_config(WORK)
    verify_config(cfg)
    config = cfg.model_dump(mode="json", exclude={"profiles", "trace_dir", "memory_file"})
    requests = {}
    permissions = None
    WORK.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        for name in SCHEDULE:
            item, runtime = await first_request(tasks[name], cfg, evidence[name]["baseline"], Path(tmp))
            requests[name] = item
            if permissions is None:
                permissions = runtime["permissions"]
            require(runtime["permissions"] == permissions, f"{name} 工具权限与其他任务不一致")
    package = ROOT / "src/agent_harness"
    actual = {p.relative_to(package).as_posix(): sha256(p.read_bytes()).hexdigest() for p in package.rglob("*.py")}
    result = dict(
        schema="dev30-public-v1", head=head, commit=commit, source_clean=clean,
        entrypoints=source(commit) if commit else None, working_source_sha256=manifest_digest(actual),
        working_entrypoints_sha256={name: actual[name] for name in ENTRYPOINTS},
        script_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
        python=platform.python_version(), packages={k: version(k) for k in ("pydantic", "openai", "httpx")},
        provider=cfg.provider.value, model=cfg.model, config=config, pricing=cfg.pricing_digest,
        required_image=DEV_IMAGE, image_inspected=False, generation=completion_options(cfg, cfg.max_output_tokens),
        permissions=permissions, use_mcp=False, explore_team=cfg.explore_team, review_diff=cfg.review_diff,
        schedule=list(SCHEDULE), repeats=1, concurrency=2, tasks=evidence, tasks_digest=manifest_digest(evidence),
        registered_public_inputs=manifest_digest(evidence) == DEV_TASKS_DIGEST, first_requests=requests,
    )
    if reference is not None:
        result["reference"] = compare_reference(reference, result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, help="既有 dev30 历史目录，省略时只生成公开清单")
    parser.add_argument("--output", help="写入专用目录中的新 JSON 文件名，省略时打印 JSON")
    args = parser.parse_args()
    if args.output and not re.fullmatch(r"[a-zA-Z0-9_-]+\.json", args.output):
        parser.error("--output 只接受简单 JSON 文件名")
    result = asyncio.run(build_manifest(args.reference))
    data = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if args.output:
        with (WORK / args.output).open("x", encoding="utf-8", newline="\n") as output:
            output.write(data)
    else:
        print(data, end="")


if __name__ == "__main__":
    main()

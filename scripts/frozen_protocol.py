"""冻结诊断和盲测的分配、真实运行配置及材料。离线核对不启动 Docker 或模型。"""
from __future__ import annotations

from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import platform
import random
import re
from uuid import uuid4

import agent_harness
from agent_harness.closeout import CloseoutConfig
from agent_harness.config import AgentConfig
from agent_harness.evals.runner import BenchmarkTask, build_trial_spec
from agent_harness.plan import PlanState, create_plan_tool
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.sandbox.candidate import is_test_rel_path, tree_hashes
from agent_harness.sandbox.patch import manifest_digest
from agent_harness.tools import create_builtin_registry
from agent_harness.tools.repository import RepositoryIndex, register_index
from scripts import blind_suite, closeout_suite, frozen_suite
from scripts.blind_checks import IMAGE
from scripts.real_suite import DATA, ROOT, task_prompt
from scripts.study_report import require


VERSION = "frozen-study-v1"
SEED = 1124
MODEL = "deepseek-flash"
ARMS = tuple("ABCDEFG")
PURPOSES = ("preflight", "smoke", "experiment")
PUBLIC_REPORT = "cc6d19160d89064d658f6d85a521caccd5d0ac07fc0f6e2e50b9da05422526fd"
# 公开 v2 记录不含上游目录及隐藏文件，另绑定已核实的 20 题完整装配。
PUBLIC_TREES = "caa6054110822626e88186a9a193c0649c9a63f1a11819c54ccd1fa590ae9901"
DEPENDENCIES = ("defusedxml", "pydantic", "pydantic-core", "openai", "httpx", "python-dotenv",
                "filelock", "PyYAML", "jsonschema", "referencing", "mcp", "anyio")


def config_for(variant: str, purpose: str, trace_dir: Path = Path("traces")) -> AgentConfig:
    """只构造无凭据的官方配置。覆盖清单由 build_trial_spec 按题注入。"""
    require(variant in ("current", *ARMS) and purpose in PURPOSES, "组名或批次用途无效")
    return AgentConfig(
        max_steps=25, max_requests=25, max_cost_usd=1e-7 if purpose == "smoke" else .35,
        temperature=0, max_output_tokens=1024, assistant_max_output_tokens=1024,
        input_token_upper_bound=65536, tool_timeout_sec=90, sandbox_mode="docker", docker_image=IMAGE,
        trace_dir=trace_dir, enable_memory=False, enable_lessons=False, skills=False, match_skills=False,
        retrieval="off" if variant == "current" else "graph",
        closeout=CloseoutConfig(coverage=variant in tuple("BCDEFG"), hint=variant in tuple("CDEFG")),
        explore=variant == "D", explore_evidence=variant == "D",
        explore_team=variant in ("E", "G"), review_diff=variant in ("F", "G"),
    ).with_model(MODEL)


def source_digest() -> str:
    # 必须核对实际 import 的源码，防止从其他已安装的版本运行。
    source = ROOT / "src/agent_harness"
    require(Path(agent_harness.__file__).resolve().parent == source, "请用当前源码目录 src 运行冻结对照")
    paths = [ROOT / "pyproject.toml", *source.rglob("*.py"), *(ROOT / "scripts").glob("*.py")]
    return manifest_digest({p.relative_to(ROOT).as_posix(): sha256(blind_suite.text(p)).hexdigest()
                            for p in paths})


def host() -> dict:
    return dict(python=platform.python_version(), system=platform.system(), machine=platform.machine(),
                dependencies={key: version(key) for key in DEPENDENCIES})


def archive(mode: str) -> dict:
    if mode == "blind":
        return blind_suite.frozen_report()
    require(mode == "diagnostic", "实验阶段无效")
    report = json.loads(blind_suite.text(closeout_suite.FROZEN))
    frozen_suite.verify_report(report)
    require(manifest_digest(report) == PUBLIC_REPORT, "public-v2 冻结摘要不符")
    return report


def _arms(mode: str, candidate: str | None) -> tuple[list[str], str | None]:
    if mode == "diagnostic":
        require(candidate is None, "诊断阶段不能预选候选")
        return ["current", *ARMS], None
    require(mode == "blind" and candidate in ARMS, "盲测需要预先指定 A–G 中的候选")
    control = "C" if candidate in ("D", "E", "F", "G") else None
    return [candidate, "current"] + ([control] if control else []), control


def assignments(report: dict, arms: list[str], repeats: int, eval_id: str) -> list[dict]:
    """同一题和重复紧邻。每层轮换起点并交替反向，平衡位置和相邻前驱。"""
    records = report["tasks"]
    rng = random.Random(SEED)
    tasks = sorted(records)
    rng.shuffle(tasks)
    strata = {key: "single" if len(records[key]["changed"]) == 1 else "cross" for key in tasks}
    rank = {key: i for i, key in enumerate(sorted(tasks, key=lambda k: strata[k] == "cross"))}
    count = len(tasks) * len(arms) * repeats

    result = []

    def add(key, name, index):
        result.append(dict(task_id=key, variant=name, trial_index=index, stratum=strata[key],
                           run_id=f"{eval_id}-{name}-{key}-t{index}"))

    if arms[0] == "current":
        for key in tasks:
            add(key, "current", 1)
        arms = arms[1:]
    n = len(arms)
    # Williams 次序在正反向块内配平相邻前驱。奇数组的完整周期含 2n 行。
    offsets = [((i + 1) // 2 if i % 2 else -(i // 2)) for i in range(n)]
    for index in range(1, repeats + 1):
        if index > 1:
            rng.shuffle(tasks)
        for key in tasks:
            order = offsets[::-1] if rank[key] // n % 2 else offsets
            for offset in order:
                add(key, arms[(rank[key] + index - 1 + offset) % n], index)
    require(len({row["run_id"] for row in result}) == len(result) == count, "试次缺失或重复")
    return result


def _declared_task(mode: str, key: str, record: dict, rows: dict) -> BenchmarkTask:
    """仅用于离线构造评测入口元数据，不执行未装配的任务。"""
    number = key[-2:]
    if mode == "blind":
        files, _ = blind_suite.checks(blind_suite.read_case(number))
        return BenchmarkTask(**json.loads(files["task.json"]), repo_path=blind_suite.CASES / number)
    row = rows[key]
    return BenchmarkTask(
        task_id=key, title=row["title"], bug_type=row["kind"], repo_path=DATA / "checks" / number,
        difficulty="hard" if row["kind"] in ("refactor", "integration") else "medium",
        prompt=task_prompt(row) + frozen_suite.PROMPT_DETAILS.get(number, ""),
        requirements=closeout_suite.bind_instances(frozen_suite.mapping_for(number), record["instances"]),
    )


def _toolset(cfg: AgentConfig) -> tuple[dict, str]:
    # 只装配工具定义。实际检索索引始终由每个隔离沙盒独立建立。
    box = SandboxWorkspace.from_existing_dir(DATA, mode="docker", docker_image=IMAGE)
    registry = create_builtin_registry(box, default_timeout_sec=cfg.tool_timeout_sec, edit_feedback=cfg.edit_feedback)
    registry.register(create_plan_tool(PlanState()))
    if cfg.retrieval == "graph":
        register_index(registry, RepositoryIndex(box.root), cfg.retrieval)
    permissions = {spec.name: spec.permission_level.value for spec in registry.list_specs()}
    return permissions, manifest_digest({"tools": registry.to_openai_tools()})


def _settings(task: BenchmarkTask, arms: list[str], purpose: str) -> tuple[dict, dict]:
    settings, schemas = {}, {}
    for arm in arms:
        cfg = config_for(arm, purpose)
        public = build_trial_spec(config=cfg, task=task, run_id=task.task_id).public_config()
        public.pop("requirements_digest")
        public.pop("requirements_count")
        permissions, schemas[arm] = _toolset(cfg)
        settings[arm] = dict(public, tools=sorted(permissions), permissions=permissions, policy="AutoApprovePolicy",
                             model_source=cfg.active_profile.model_source, price_source=cfg.active_profile.price_source)
    return settings, schemas


def _identity(task: BenchmarkTask) -> dict:
    spec = build_trial_spec(config=config_for("B", "preflight"), task=task, run_id=task.task_id)
    return dict(
        prompt_sha256=sha256(task.prompt.encode()).hexdigest(), difficulty=task.difficulty,
        mapping_digest=manifest_digest({r.id: r.model_dump(mode="json") for r in task.requirements}),
        requirements_count=len(task.requirements), requirements_digest=spec.public_config()["requirements_digest"],
    )


def _digests(files: dict[str, str]) -> dict:
    visible = {p: h for p, h in files.items() if not p.startswith("hidden_tests/")}
    hidden = {p.removeprefix("hidden_tests/"): h for p, h in files.items() if p.startswith("hidden_tests/")}
    require(hidden and "task.json" in visible, "任务缺少终审或公开声明")
    return dict(tree_digest=manifest_digest(files), baseline_digest=manifest_digest(visible),
                tests_digest=manifest_digest({p: h for p, h in visible.items() if is_test_rel_path(p)}),
                hidden_digest=manifest_digest(hidden), environment_digest=manifest_digest({"mode": "docker", "image": IMAGE}))


def checked_tree(folder: Path, *, hidden: bool = False) -> dict[str, str]:
    files = tree_hashes(folder, hidden=hidden)
    # 文件摘要不包含空目录，list_files 却能看见目录名。
    known = {folder / parent for name in files for parent in Path(name).parents if parent != Path(".")}
    require({p for p in folder.rglob("*") if p.is_dir()} == known, "工作树含未登记的目录")
    return files


def _public_trees(suite: Path, report: dict) -> dict:
    root = suite / "suite"
    require(sorted(p.name for p in root.iterdir()) == sorted(report["tasks"]), "诊断套件目录存在缺项或无关材料")
    observed = json.loads(blind_suite.text(suite / "suite.json"))
    require(observed["version"] == report["version"] and observed["pytest_template_sha256"] ==
            report["pytest_template_sha256"] and set(observed["tasks"]) == set(report["tasks"]), "诊断套件元数据异常")
    for field in ("image_id", "target", "sandbox_python", "pytest"):
        require(observed["environment"][field] == report["environment"][field], "诊断套件构建环境不匹配")
    trees, portable = {}, {}
    for key, expected in report["tasks"].items():
        record = observed["tasks"][key]
        # 默认重建不要求操作者持有私有的历史试次目录。
        without_history = {k: v for k, v in expected.items() if k != "history"}
        require(record in (expected, without_history) and record == json.loads(blind_suite.text(suite / (key + ".json"))),
                f"{key} 诊断来源或检测记录已变更")
        folder = root / key
        files = checked_tree(folder, hidden=True)
        trees[key] = _digests(files)
        for name in files:
            if name in ("acceptance/test_public.py", "hidden_tests/test_hidden.py", "task.json", "pytest.ini") or (
                    name.startswith("requirements_public/")):
                files[name] = frozen_suite.text_digest((folder / name).read_bytes())
        hidden = DATA / "checks" / key[-2:] / "test_hidden.py"
        require(files["hidden_tests/test_hidden.py"] == sha256(blind_suite.text(hidden)).hexdigest(),
                f"{key} 终审字节与登记源码不符")
        portable[key] = manifest_digest(files)
    require(manifest_digest(portable) == PUBLIC_TREES, "诊断材料与受信任的 public-v2 字节不一致")
    return trees


def materialize(suite: Path, report: dict) -> tuple[dict[str, BenchmarkTask], dict]:
    suite = suite.absolute()
    require((suite / "suite").resolve() == suite / "suite", "套件目录被重定向")
    if report["version"] == blind_suite.VERSION:
        tasks = blind_suite.load_tasks(suite)
        trees = {k: _digests(r["production"] | r["checks"]) for k, r in report["tasks"].items()}
    else:
        trees = _public_trees(suite, report)
        tasks = closeout_suite.load_tasks(suite, task_ids=tuple(sorted(trees)))
    return tasks, trees


def _definition(mode: str, purpose: str, candidate: str | None, eval_id: str, report: dict) -> tuple[dict, dict]:
    arms, control = _arms(mode, candidate)
    require(purpose in PURPOSES and re.fullmatch(r"frozen-[0-9a-f]{16}", eval_id), "用途或批次编号不符")
    rows = {r["id"]: r for r in json.loads((DATA / "manifest.json").read_bytes())}
    tasks = {key: _declared_task(mode, key, entry, rows) for key, entry in report["tasks"].items()}
    repeats = 3 if mode == "blind" else 1
    jobs = assignments(report, arms, repeats, eval_id)
    cfg = config_for(arms[0], purpose)
    profile = cfg.active_profile
    require(not cfg.has_api_key and cfg.base_url == "https://api.deepseek.com" and cfg.pricing_mode == "priced"
            and (profile.input_price_per_1m_usd, profile.cached_input_price_per_1m_usd,
                 profile.output_price_per_1m_usd) == (.30, .006, 1.20), "官方端点或冻结估价不一致")
    pricing = profile.model_dump(mode="json", exclude={"provider", "model", "base_url", "api_key"})
    pricing.update(pricing_digest=cfg.pricing_digest, reserve_per_request_usd=cfg.estimate_cost_usd(
        cfg.input_bound, cfg.max_output_tokens))
    configs, tool_digests = _settings(next(iter(tasks.values())), arms, purpose)
    return dict(
        version=VERSION, mode=mode, purpose=purpose, eval_id=eval_id, candidate=candidate, control=control,
        arms=arms, repeats=repeats, assignments=jobs, seed=SEED, provider="deepseek", model=MODEL,
        model_aliases=["deepseek-v4-flash"], endpoint_digest=sha256(cfg.base_url.encode()).hexdigest(),
        temperature=cfg.temperature, max_steps=cfg.max_steps, max_requests=cfg.request_limit,
        max_output_tokens=cfg.max_output_tokens, input_token_upper_bound=cfg.input_bound,
        max_cost_usd=cfg.max_cost_usd, pricing=pricing, budget_usd=round(len(jobs) * cfg.max_cost_usd, 8),
        request_ceiling=len(jobs) * cfg.request_limit, concurrency=1, request_concurrency=2,
        tool_timeout_sec=cfg.tool_timeout_sec, trial_timeout_sec=1800, request_timeout_sec=60,
        docker_image=IMAGE, environment=blind_suite.ENVIRONMENT, suite_version=report["version"],
        suite_digest=manifest_digest(report), configs=configs, tool_digests=tool_digests,
    ), tasks


def describe(mode: str, candidate: str | None = None) -> dict:
    """从已提交的真实归档取得分配声明，不带执行绑定，不能启动或计入正式试次。"""
    return _definition(mode, "preflight", candidate, "frozen-" + uuid4().hex[:16], archive(mode))[0]


def expected_runtime(plan: dict, assignment: dict) -> dict:
    arm = assignment["variant"]
    settings = plan["configs"][arm]
    task = plan["tasks"][assignment["task_id"]]
    coverage = settings["closeout"]["coverage"]
    return dict(settings, binding_digest=task["bindings"][arm],
                requirements_count=task["requirements_count"] if coverage else 0,
                requirements_digest=task["requirements_digest"] if coverage else sha256(b"[]").hexdigest())


def check_specs(plan: dict, tasks: dict[str, BenchmarkTask], run: Path, *, bind: bool = False) -> None:
    """每次分配走真实评测入口。绑定包含本机绝对位置，离线复算只用原绑定。"""
    for job in plan["assignments"]:
        arm, key = job["variant"], job["task_id"]
        task = tasks[key]
        cfg = config_for(arm, plan["purpose"], run / "traces")
        spec = build_trial_spec(config=cfg, task=task, run_id=job["run_id"])
        if bind:
            plan["tasks"][key]["bindings"].setdefault(arm, spec.binding_digest)
        expected = expected_runtime(plan, job)
        require(spec.task == task.prompt and spec.repo == task.repo_path and spec.run_id == job["run_id"]
                and spec.binding_digest == expected["binding_digest"] and not spec.config.has_api_key
                and spec.config.closeout.requirements == (task.requirements if cfg.closeout.coverage else ())
                and all(expected[k] == v for k, v in spec.public_config().items()), "分配与实际 RunSpec 不一致")


def make_plan(run: Path, suite: Path, mode: str, purpose: str, candidate: str | None, eval_id: str) -> dict:
    report = archive(mode)
    plan, declared = _definition(mode, purpose, candidate, eval_id, report)
    tasks, trees = materialize(suite, report)
    for key, task in tasks.items():
        require(task == declared[key].model_copy(update={"repo_path": task.repo_path}), "装配题面或需求与冻结版本不同")
    plan.update(
        source_digest=source_digest(), host=host(), run_path_digest=sha256(str(run.resolve()).encode()).hexdigest(),
        tasks={key: dict(**_identity(task), **trees[key], bindings={}) for key, task in tasks.items()},
    )
    check_specs(plan, tasks, run, bind=True)
    plan["protocol_digest"] = manifest_digest(plan)
    return plan


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def validate_plan(plan: dict) -> None:
    """从受信任归档重建分配和策略。仅声明本机环境，实际执行还要重新检查宿主、程序与材料。"""
    try:
        _validate_plan(plan)
    except (TypeError, KeyError, AttributeError) as exc:
        raise ValueError("计划字段缺失或格式不符") from exc


def _validate_plan(plan: dict) -> None:
    report = archive(plan["mode"])
    expected, tasks = _definition(plan["mode"], plan["purpose"], plan["candidate"], plan["eval_id"], report)
    extra = {"source_digest", "host", "run_path_digest", "tasks", "protocol_digest"}
    require(set(plan) == set(expected) | extra and manifest_digest(expected) ==
            manifest_digest({key: plan[key] for key in expected}), "组别、分配、预算或实验配置与协议不符")
    require(_is_digest(plan["source_digest"]) and _is_digest(plan["run_path_digest"])
            and manifest_digest({k: v for k, v in plan.items() if k != "protocol_digest"}) == plan["protocol_digest"],
            "计划摘要不一致")
    info = plan["host"]
    require(set(info) == {"system", "machine", "python", "dependencies"} and set(info["dependencies"]) == set(DEPENDENCIES)
            and all(isinstance(v, str) and re.fullmatch(r"[\w.+-]{1,64}", v)
                    for v in (info["system"], info["machine"], info["python"], *info["dependencies"].values())),
            "宿主环境声明异常")
    require(plan["tasks"].keys() == tasks.keys(), "冻结任务集合不完整")
    for key, task in tasks.items():
        item = plan["tasks"][key]
        identity = _identity(task)
        fields = {"tree_digest", "baseline_digest", "tests_digest", "hidden_digest", "environment_digest"}
        require(set(item) == set(identity) | fields | {"bindings"} and all(_is_digest(item[k]) for k in fields)
                and set(item["bindings"]) == set(plan["arms"]) and all(map(_is_digest, item["bindings"].values()))
                and manifest_digest(identity) == manifest_digest({k: item[k] for k in identity})
                and item["environment_digest"] == manifest_digest({"mode": "docker", "image": IMAGE}),
                f"{key} 题面、清单或运行绑定不符")
        if plan["mode"] == "blind":
            record = report["tasks"][key]
            require(_digests(record["production"] | record["checks"]) == {k: item[k] for k in fields},
                    f"{key} 盲测材料摘要异常")

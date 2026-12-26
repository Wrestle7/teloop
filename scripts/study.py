import argparse
import asyncio
import hashlib
import json
import os
import random
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from agent_harness.config import AgentConfig, LLMProvider
from agent_harness.evals.runner import TrialResult, load_benchmark_tasks, run_single_trial
from agent_harness.memory.ablation import ablated_lesson, reviewed_bank
from agent_harness.sandbox import check_docker_available

MEMORY_STUDIES = {"memory", "recall", "memory_lifecycle"}
SKILL_STUDIES = {"skills": Path("examples/skills"), "skill_selection": Path("examples/project/skills")}

DELIVERY = {
    "current": {"enable_observation_masking": True, "edit_feedback": "preview"},
    "candidate": {"enable_observation_masking": True, "edit_feedback": "snapshot", "read_window_chars": 24000},
}

STUDIES = {
    "navigation": {
        "off": {},
        "hybrid": {"retrieval": "hybrid"},
        "graph": {"retrieval": "graph"},
        "explorer": {"retrieval": "graph", "explore": True},
        "cited": {"retrieval": "graph", "explore": True, "explore_evidence": True},
    },
    "release_small": DELIVERY,
    "release_real": DELIVERY,
    "retention": {
        "off": {"enable_observation_masking": False},
        "compact": {"enable_observation_masking": True},
        "retained": {"enable_observation_masking": True, "retain_observation_chars": 64000},
    },
    "progress": {"off": {"progress_reminder": False}, "on": {"progress_reminder": True}},
    "holdout": {"off": {"progress_reminder": False}, "on": {"progress_reminder": True}},
    "fold": {
        "off": {"enable_observation_masking": False},
        "preview": {"enable_observation_masking": True},
        "snapshot": {"enable_observation_masking": True, "edit_feedback": "snapshot"},
    },
    "edit": {"minimal": {"edit_feedback": "minimal"}, "preview": {"edit_feedback": "preview"}},
    "guard": {
        "file": {"enable_observation_masking": True, "legacy_file_read_count": True},
        "range": {"enable_observation_masking": True, "legacy_file_read_count": False},
    },
    "window": {
        "snapshot": {"enable_observation_masking": True, "edit_feedback": "snapshot"},
        "adaptive": {"enable_observation_masking": True, "edit_feedback": "snapshot", "read_window_chars": 24000},
    },
    "retrieval": {mode: {"retrieval": mode} for mode in ("off", "map", "references", "hybrid")},
    "explore": {"single": {}, "explorer": {"explore": True}},
    "memory": {"without": {"enable_memory": True, "max_memory_lessons": 0},
               "with": {"enable_memory": True}},
    "memory_lifecycle": {
        "none": {"max_memory_lessons": 0},
        "active": {},
        "retired": {},
    },
    "recall": {"without": {"enable_memory": True, "max_memory_lessons": 0},
               "tag_pairs": {"enable_memory": True, "memory_tag_pairs": True}},
    "skills": {"off": {}, "on": {"skills": True}},
    "skill_selection": {"off": {}, "catalog": {"skills": True},
                        "matched": {"skills": True, "match_skills": True}},
}


def code_hash():
    h = hashlib.sha256()
    for path in sorted(Path("src/agent_harness").rglob("*.py")):
        h.update(path.as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def schedule(tasks, variants, repeats, seed):
    rng = random.Random(seed)
    for repeat in range(1, repeats + 1):
        ids = sorted(tasks)
        rng.shuffle(ids)
        for idx, task_id in enumerate(ids):
            offset = (idx + repeat) % len(variants)
            for arm in variants[offset:] + variants[:offset]:
                yield task_id, arm, repeat


async def main():
    if sys.argv[1:2] == ["frozen"]:
        from scripts.frozen_study import main as frozen_main

        return await frozen_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description="同题交错运行模型实验，原始轨迹只存于 runs")
    parser.add_argument("study", choices=STUDIES)
    parser.add_argument("suite", type=Path)
    parser.add_argument("--tasks", nargs="+")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--provider", choices=[p.value for p in LLMProvider], default="deepseek")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--steps", type=int, default=25)
    parser.add_argument("--seed", type=int, default=1124)
    parser.add_argument("--memory-file", type=Path)
    parser.add_argument("--retired-file", type=Path, help="消融实验中仅停用一条经验的 JSONL")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--max-estimate", type=float, required=True,
                        help="预计费用达到该美元数后不再派发新任务，在途请求会继续完成")
    args = parser.parse_args()
    if not (1 <= args.repeats <= 20 and 1 <= args.concurrency <= 8 and args.max_estimate > 0):
        parser.error("请检查重复次数、并发和批次预算")
    raw = AgentConfig.from_env(provider=args.provider, sandbox_mode="docker")
    if not raw.has_api_key:
        parser.error(f"{raw.provider.value} 缺少 API Key")
    options = dict(enable_plan_tool=True, enable_memory=False, enable_observation_masking=False,
                   progress_reminder=True, explore=False, skills=False, retrieval="off",
                   edit_feedback="preview", read_window_chars=0, memory_tag_pairs=False,
                   retain_observation_chars=0, legacy_file_read_count=False, temperature=0.0,
                   max_steps=args.steps, max_cost_usd=0.35, keep_recent_tool_messages=2,
                   protect_unique_read_files=6)
    if args.study in {"navigation", "memory_lifecycle", "skill_selection"}:
        options.update(enable_observation_masking=True, retain_observation_chars=64000,
                       retrieval_packages_only=True, explore_evidence=False, match_skills=False,
                       tool_timeout_sec=raw.tool_timeout_sec)
    if args.retired_file and args.study != "memory_lifecycle":
        parser.error("--retired-file 仅用于 memory_lifecycle")
    if args.study in MEMORY_STUDIES:
        if not args.memory_file or not args.memory_file.is_file():
            parser.error("记忆实验需要 --memory-file")
        options["memory_file"] = args.memory_file
    if args.study == "memory_lifecycle":
        if not args.retired_file:
            parser.error("单条消融实验需要 --retired-file")
        removed = ablated_lesson(args.memory_file, args.retired_file)
        options.update(enable_memory=True, memory_tag_pairs=True, max_memory_lessons=3)
    ready = check_docker_available(raw.docker_image)
    if not ready.ready:
        parser.error(ready.detail)
    tasks = {t.task_id: t for t in load_benchmark_tasks(args.suite)}
    if args.tasks:
        tasks = {k: tasks[k] for k in args.tasks}
    if not tasks:
        parser.error("没有可执行任务")
    if args.study == "holdout" and set(tasks) != {f"task_real_{i:02d}" for i in range(17, 21)}:
        parser.error("holdout 固定为新增的 17 至 20 号任务")
    if args.study in {"release_small", "release_real"}:
        real = args.study == "release_real"
        if len(tasks) != 20 or any(t.startswith("task_real_") != real for t in tasks):
            parser.error("组合复测须使用指定类型的完整 20 题")
    if args.study in MEMORY_STUDIES:
        source_file = args.memory_file.with_name("sources.json")
        if source_file.exists():
            overlap = set(json.loads(source_file.read_text(encoding="utf8")).values()) & tasks.keys()
            if overlap:
                parser.error(f"经验来源题不能参与复用评测 {sorted(overlap)}")
    arms = {name: dict(overrides) for name, overrides in STUDIES[args.study].items()}
    if args.study == "memory_lifecycle":
        if {item.source_task for item in reviewed_bank(args.memory_file).values()} & tasks.keys():
            parser.error("评测包含经验条目自身的来源题")
        arms["retired"]["memory_file"] = args.retired_file
    jobs = list(schedule(tasks, list(arms), args.repeats, args.seed))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = args.output or Path("runs") / f"study-{args.study}-{stamp}-{uuid4().hex[:6]}"
    if not out.resolve().is_relative_to(Path("runs").resolve()):
        parser.error("输出目录须位于 runs 下")
    out.mkdir(parents=True, exist_ok=False)
    if args.study in SKILL_STUDIES:
        # 仅改变技能功能开关，两臂可见的公开文件和保留验收文件均保持一致。
        for key, task in tasks.items():
            fixture = (out / "fixture" / key).resolve()
            shutil.copytree(task.repo_path, fixture)
            shutil.copytree(SKILL_STUDIES[args.study], fixture / ".agents" / "skills")
            tasks[key] = task.model_copy(update={"repo_path": fixture})
    options["trace_dir"] = out / "traces"
    configs = {arm: AgentConfig.model_validate({**raw.model_dump(), **options, **overrides})
               for arm, overrides in arms.items()}
    provenance = dict(study=args.study, model=raw.model, provider=raw.provider, temperature=options["temperature"],
                      docker_image=raw.docker_image, python=sys.version.split()[0], code_sha256=code_hash(),
                      config=options, arms=arms, seed=args.seed, jobs=jobs, concurrency=args.concurrency,
                      max_estimate=args.max_estimate, suite=args.suite.as_posix(),
                      tasks={k: hashlib.sha256(t.prompt.encode()).hexdigest() for k, t in tasks.items()})
    if args.study in MEMORY_STUDIES:
        provenance["memory_sha256"] = hashlib.sha256(args.memory_file.read_bytes()).hexdigest()
    if args.study == "memory_lifecycle":
        provenance["retired_lesson"] = removed
        provenance["retired_sha256"] = hashlib.sha256(args.retired_file.read_bytes()).hexdigest()
    if args.study in SKILL_STUDIES:
        provenance["skills_sha256"] = {p.as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                       for p in sorted(SKILL_STUDIES[args.study].rglob("*.md"))}
    if (args.suite.parent / "verification.jsonl").exists():
        provenance["verification_sha256"] = hashlib.sha256(
            (args.suite.parent / "verification.jsonl").read_bytes()).hexdigest()
    (out / "study.json").write_text(json.dumps(provenance, default=str, indent=2), encoding="utf8")
    print(out, len(jobs), flush=True)
    queue = iter(jobs)
    rows: list[TrialResult] = []
    halted = False
    async def worker():
        nonlocal halted
        while not halted:
            job = next(queue, None)
            if not job:
                return
            if sum(t.cost_usd for t in rows) >= args.max_estimate:
                halted = True
                return
            key, arm, idx = job
            trial = await run_single_trial(eval_id=out.name, variant=arm, config=configs[arm],
                                           task=tasks[key], trial_index=idx)
            with (out / "trials.jsonl").open("a", encoding="utf8") as f:
                f.write(trial.model_dump_json() + "\n")
                f.flush()
                os.fsync(f.fileno())
            rows.append(trial)
            print(len(rows), key, arm, idx, trial.passed, trial.stop_reason, trial.steps_used,
                  trial.total_tokens, round(sum(t.cost_usd for t in rows), 3), flush=True)
            if trial.error or trial.patch_error:
                halted = True
    await asyncio.gather(*(worker() for _ in range(args.concurrency)))
    if halted or len(rows) != len(jobs):
        raise RuntimeError("批次因预算或执行异常中止，已保存试次及 Trace，请复核")
    for arm in arms:
        group = [t for t in rows if t.variant == arm]
        print(arm, len(group), "通过", sum(t.passed for t in group), "正常通过",
              sum(t.completed_and_passed for t in group), "总 tokens", sum(t.total_tokens for t in group))


if __name__ == "__main__":
    asyncio.run(main())

"""按真实事件复盘试次。失败现象与人工核实的原因分开，候选经验不会自动写入工作记忆。"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path
import posixpath
import tempfile

from agent_harness.evals.runner import TrialResult, _classify_bad_case
from agent_harness.memory.store import (
    FailureMemoryStore, LightweightMemoryManager, MemoryStatus, reviewed_lesson,
)
from agent_harness.sandbox import SandboxWorkspace
from agent_harness.trace import read_trace

CAUSES = {
    "localization", "context_loss", "tool_error", "edit_mismatch", "partial_fix",
    "spec_mismatch", "requirement_misread", "test_environment", "budget", "unknown",
}


def audit(run: Path, trial: TrialResult, changed: set[str]) -> dict:
    result = dict(run_id=trial.run_id, task=trial.task_id, passed=trial.passed,
                  completed_and_passed=trial.completed_and_passed, stop=trial.stop_reason,
                  observation="PASS" if trial.completed_and_passed else _classify_bad_case(trial),
                  verifier=trial.verifier_reason, patch=bool(trial.patch_path),
                  patch_error=bool(trial.patch_error), steps=trial.steps_used, tokens=trial.total_tokens,
                  completion_tokens=trial.completion_tokens, edits=[], failures={}, lesson_ids=[],
                  first_reads={}, edit_step_tokens=0, repeat_edit_step_tokens=0, reminder_steps=[])
    trace = run / "traces" / (trial.run_id + ".jsonl")
    if not trace.resolve().is_relative_to((run / "traces").resolve()):
        raise ValueError(trial.run_id)
    if not trace.is_file() and trial.error:
        result["trace_missing"] = True
        return result
    costs, calls = {}, {}
    errors = Counter()
    first_edit, edit_steps, repeated = {}, set(), set()
    for event in read_trace(trace):
        if event.run_id != trial.run_id:
            raise ValueError(f"混入其他试次 {trace.name}")
        p, step = event.payload, event.step
        if event.event_type == "memory_loaded":
            result["lesson_ids"] = p["lesson_ids"]
        elif event.event_type == "progress_reminder":
            result["reminder_steps"].append(step)
        elif event.event_type == "llm_response":
            costs[step] = p["usage"]["completion_tokens"]
        elif event.event_type == "tool_call":
            try:
                args = json.loads(p["arguments_raw"])
            except json.JSONDecodeError:
                args = {}
            calls[p["id"]] = args if isinstance(args, dict) else {}
        elif event.event_type == "tool_result":
            args = calls.get(p["tool_call_id"], {})
            path = posixpath.normpath(str(args.get("path", "")).replace("\\", "/"))
            if not p["ok"]:
                error = p["error_type"] or "unknown"
                if error == "pytest_failed" and p.get("exit_code") not in (None, 1):
                    error = "pytest_error"
                errors[error] += 1
            if p["name"] == "read_file" and p["ok"] and path in changed:
                result["first_reads"].setdefault(path, step)
            if p["name"] == "edit_file":
                edit_steps.add(step)
                # 同轮的多个编辑共享一次模型输出，只计跨轮再次编辑同一路径。
                if path != "." and first_edit.setdefault(path, step) < step:
                    repeated.add(step)
                result["edits"].append(dict(step=step, path=path, ok=p["ok"],
                                            old_chars=len(str(args.get("old_text", ""))),
                                            new_chars=len(str(args.get("new_text", "")))))
    result["failures"] = dict(errors)
    result["edit_step_tokens"] = sum(costs[k] for k in edit_steps)
    result["repeat_edit_step_tokens"] = sum(costs[k] for k in repeated)
    return result


def published_lessons(directory: Path, retire: set[str], *, extended: bool = False):
    """用随项目发布的首轮脱敏记录重建跨题经验库，不依赖原始轨迹。"""
    trial_file = directory / "results/deepseek-060647.json"
    review_file = directory / "reviews/deepseek-060647.json"
    trials = json.loads(trial_file.read_text(encoding="utf8"))["trials"]
    reviews = json.loads(review_file.read_text(encoding="utf8"))
    if extended:
        extra = json.loads((directory / "reviews/reuse-lessons.json").read_text(encoding="utf8"))
        for key, lesson in extra.items():
            if key not in reviews or "lesson" in reviews[key]:
                raise ValueError(f"新增经验没有独立的原始复核记录 {key}")
            reviews[key]["lesson"] = lesson
    lessons, sources = {}, {}
    for trial in trials:
        key = f"{trial['eval_id']}-masking_off-{trial['task_id']}-t1"
        review = reviews.pop(key, None)
        if not review or "lesson" not in review:
            continue
        if (trial["passed"] or not trial["patch_reproduced"] or not review.get("evidence")
                or review["cause"] not in CAUSES - {"unknown", "spec_mismatch"}
                or trial["reviewed_cause"] != review["cause"] or trial["evidence"] != review["evidence"]):
            raise ValueError(f"经验缺少已核实的失败依据 {key}")
        stamp = datetime.strptime(trial["eval_id"][:20], "eval-%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
        review["lesson"].setdefault("updated_at", stamp)
        lesson = reviewed_lesson(review, trial["task_id"], key)
        if lesson.id in lessons:
            raise ValueError("经验 ID 重复")
        if lesson.id in retire:
            lesson = lesson.model_copy(update={"status": MemoryStatus.DEPRECATED})
        lessons[lesson.id] = lesson
        sources[lesson.id] = trial["task_id"]
    if not lessons or reviews or retire - lessons.keys():
        raise ValueError("公开试次与复核文件不一致")
    return lessons, sources


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run", type=Path, nargs="?")
    parser.add_argument("--published", action="store_true", help="仅依据随仓库发布的已核实记录重建经验")
    parser.add_argument("--extended", action="store_true", help="附加已复核的迭代器和序列化经验")
    parser.add_argument("--verification", type=Path, help="可传入本批出题目录的 verification.jsonl")
    parser.add_argument("--reviews", type=Path, help="按完整 run_id 登记有证据的归因和经验")
    parser.add_argument("--retire", action="append", default=[], help="将指定经验标为 deprecated")
    parser.add_argument("--probe-task", type=Path, help="在不同任务上离线核对复核经验的召回")
    parser.add_argument("--memory-tag-pairs", action="store_true")
    args = parser.parse_args()
    if args.extended and not args.published:
        parser.error("--extended 须与 --published 搭配")
    if args.published:
        if args.run or args.verification or args.reviews or args.probe_task or args.memory_tag_pairs:
            parser.error("--published 仅可搭配 --extended 和 --retire")
        lessons, sources = published_lessons(Path("benchmarks_real"), set(args.retire), extended=args.extended)
        Path("runs").mkdir(exist_ok=True)
        out = Path(tempfile.mkdtemp(dir="runs", prefix="memory-"))
        (out / "sources.json").write_text(json.dumps(sources, indent=2), encoding="utf8")
        store = FailureMemoryStore(out / "reviewed.jsonl")
        for lesson in lessons.values():
            store.append(lesson)
        print(store.path)
        return
    if not args.run:
        parser.error("请提供试次目录，或使用 --published")
    gold = {}
    if args.verification:
        for line in args.verification.read_text(encoding="utf8").splitlines():
            row = json.loads(line)
            gold[row["id"]] = set(row["changed"])
    trials = [TrialResult.model_validate_json(line) for line in
              (args.run / "trials.jsonl").read_text(encoding="utf8").splitlines()]
    if not trials or len({t.run_id for t in trials}) != len(trials):
        parser.error("试次为空或 run_id 重复")
    rows = [audit(args.run, t, gold[t.task_id] if args.verification else set()) for t in trials]
    reviews = json.loads(args.reviews.read_text(encoding="utf8")) if args.reviews else {}
    lessons, candidates = {}, {}
    stats = {}
    for row in rows:
        for lesson_id in set(row["lesson_ids"]):
            item = stats.setdefault(lesson_id, dict(injected=0, passed=0, completed_and_passed=0))
            for metric in item:
                item[metric] += 1 if metric == "injected" else int(row[metric])
        if row["completed_and_passed"]:
            continue
        key = row["run_id"]
        candidates[key] = dict(observation=row["observation"], cause="unknown", evidence="",
                               signals=dict(stop=row["stop"], verifier=row["verifier"],
                                            errors=row["failures"], edits_attempted=len(row["edits"]),
                                            edits_succeeded=sum(edit["ok"] for edit in row["edits"]),
                                            first_reads=row["first_reads"], reminders=row["reminder_steps"]))
        review = reviews.pop(key, None)
        if review is None:
            continue
        if review.get("cause") not in CAUSES or not review.get("evidence", "").strip():
            parser.error(f"需检查归因和证据 {key}")
        if "observation" in review and review["observation"] != row["observation"]:
            parser.error(f"原始现象不一致 {key}")
        row["review"] = review
        if "lesson" in review:
            if review["cause"] in {"unknown", "spec_mismatch"} or row["passed"]:
                parser.error(f"仅从已核实的修复失败生成经验 {key}")
            lesson = reviewed_lesson(review, row["task"], key)
            if lesson.id in lessons:
                parser.error(f"重复经验 {lesson.id}")
            if lesson.id in args.retire:
                lesson = lesson.model_copy(update={"status": MemoryStatus.DEPRECATED})
            row["review"]["lesson"] = lesson.model_dump(mode="json")
            lessons[lesson.id] = lesson
    if reviews or set(args.retire) - lessons.keys():
        parser.error("复核记录与本批候选不匹配，或待停用经验不存在")
    out = Path(tempfile.mkdtemp(dir=args.run, prefix="review-"))
    for name, data in (("audit", rows), ("candidates", candidates), ("injections", stats)):
        (out / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    store = FailureMemoryStore(out / "reviewed.jsonl")
    sources = {row["review"]["lesson"]["id"]: row["task"] for row in rows
               if "lesson" in row.get("review", {})}
    (out / "sources.json").write_text(json.dumps(sources, indent=2), encoding="utf8")
    for lesson in lessons.values():
        store.append(lesson)
    if args.probe_task:
        task = json.loads((args.probe_task / "task.json").read_text(encoding="utf8"))
        if any(row["task"] == task["task_id"] and "lesson" in row.get("review", {}) for row in rows):
            parser.error("请用非来源任务检查经验复用")
        manager = LightweightMemoryManager(memory_file=store.path, tag_pairs=args.memory_tag_pairs)
        with SandboxWorkspace(args.probe_task) as sandbox:
            bundle = manager.load_for_task(repo_root=sandbox.root, task=task["prompt"],
                                           repo_label=task["task_id"])
        print("离线召回", [c.lesson.id for c in bundle.selected_lessons], "已停用", bundle.skipped_inactive)
    print(out)
    print("试次", len(rows), "待复核及已复核候选", len(candidates), "经验条数", len(lessons))
    for key in ("tokens", "completion_tokens", "edit_step_tokens", "repeat_edit_step_tokens"):
        print(key, sum(row[key] for row in rows))
    print("记忆注入与验收", stats)


if __name__ == "__main__":
    main()

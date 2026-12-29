"""离线复算单主循环开发轨迹的提醒机会、同版本重测和只读批次耗时。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median


READ_ONLY = {"list_files", "read_file", "grep"}
POLICIES = ("logical_half", "requests_only", "combined")
TRIAL = re.compile(r"(?P<run>.+)-task_(?P<task>[gc]\d+)-t(?P<trial>\d+)", re.I)


@dataclass
class Prefix:
    """仅保留前面各轮的响应和工具回执。开发基线每轮只有一次主请求。"""

    responses: int = 0
    first_edit: int | None = None
    plan_streak: int = 0
    test_steps: set[int] = field(default_factory=set)

    def reminders(self, max_steps: int, request_limit: int, enabled: bool = True) -> dict[str, dict]:
        if self.first_edit is not None:
            return {}
        remaining = request_limit - self.responses
        physical_half = 0 < remaining <= request_limit // 2
        conditions = {
            "logical_half": enabled and max_steps >= 10 and max_steps // 2 <= self.responses < max_steps,
            "requests_only": physical_half,
            "combined": physical_half and (self.plan_streak >= 2 or len(self.test_steps) >= 2),
        }
        return {
            name: dict(step=self.responses + 1, remaining_requests=remaining,
                       prior_plan_streak=self.plan_streak, prior_test_rounds=len(self.test_steps),
                       response_opportunity=False)
            for name, eligible in conditions.items() if eligible
        }


@dataclass
class Turn:
    step: int
    tools: list[str] | None = None
    durations: list[float] = field(default_factory=list)
    pending: str | None = None
    interrupted: bool = False
    read_batch: bool = False

    def respond(self, payload: dict, request_limit: int) -> None:
        names = payload["tool_names"]
        if self.tools is not None or len(names) != payload["tool_call_count"] or self.step > request_limit:
            raise ValueError(f"第 {self.step} 轮响应重复、工具数不一致或超过请求上限")
        self.tools = names
        # 只按已声明的动作选取批次。耗时要等全部回执到齐才可核算。
        self.read_batch = len(names) >= 2 and set(names) <= READ_ONLY

    def call(self, payload: dict) -> None:
        index = len(self.durations)
        if self.pending or not self.tools or self.tools[index:index + 1] != [payload["name"]]:
            raise ValueError(f"第 {self.step} 轮工具顺序与响应不一致")
        self.pending = payload["id"]

    def receipt(self, payload: dict) -> None:
        if (not self.pending or self.pending != payload["tool_call_id"] or not self.tools
                or self.tools[len(self.durations)] != payload["name"]):
            raise ValueError(f"第 {self.step} 轮回执和调用不匹配")
        if self.read_batch and not payload["ok"]:
            raise ValueError(f"第 {self.step} 轮只读动作失败，无法沿用成功批次口径")
        elapsed = payload["duration_ms"]
        if not isfinite(elapsed) or elapsed < 0:
            raise ValueError(f"第 {self.step} 轮回执计时无效")
        self.pending = None
        self.durations.append(elapsed)

    def finish(self) -> dict | None:
        if self.pending or (not self.interrupted and
                            (self.tools is None or len(self.tools) != len(self.durations))):
            raise ValueError(f"第 {self.step} 轮缺少响应或工具回执")
        if self.read_batch:
            if len(self.durations) != len(self.tools):
                raise ValueError(f"第 {self.step} 轮只读批次不完整")
            return dict(step=self.step, calls=len(self.tools),
                        serial_ms=round(sum(self.durations), 2), longest_ms=max(self.durations))
        return None


def replay_trace(path: Path, request_limit: int) -> dict:
    prefix = Prefix()
    first = {}
    recorded, plan_steps, plan_receipts = [], [], []
    tests, batches = [], []
    tested_revision, tested_args = {}, {}
    revision = net_files = 0
    turn = None
    pending_test = None
    finished = False
    with path.open(encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            event = json.loads(line)
            kind, step, p = event["event_type"], event["step"], event["payload"]
            location = f"{path.name}:{line_no}"
            if event["run_id"] != path.stem or finished:
                raise ValueError(f"{location} 试次混入其他事件")
            if line_no == 1:
                if kind != "run_started" or "edit_file" not in p["selected_tools"]:
                    raise ValueError(f"{location} 需要支持编辑的开发集运行")
                max_steps, enabled = p["max_steps"], p["progress_reminder"]
                continue
            if kind == "progress_reminder":
                recorded.append(step)
            elif kind == "llm_request":
                if turn and (batch := turn.finish()):
                    batches.append(batch)
                if ((turn and turn.interrupted) or p["node"] != "main" or step != p["main_turn"]
                        or step != prefix.responses + 1):
                    raise ValueError(f"{location} 非连续单主请求轨迹")
                # 此时尚未读取当轮响应。保留首次触发的独立快照，随后只核对是否有响应。
                for name, snapshot in prefix.reminders(max_steps, request_limit, enabled).items():
                    first.setdefault(name, snapshot)
                turn = Turn(step)
            elif kind == "run_finished":
                if turn is None:
                    raise ValueError(f"{location} 没有主请求")
                if batch := turn.finish():
                    batches.append(batch)
                closeout = p["closeout"]
                if (revision, net_files) != (closeout["revision"], closeout["net_files"] or 0):
                    raise ValueError(f"{location} 版本或净改动与收尾记录不一致")
                if round(sum(t["duration_ms"] for t in tests), 2) != round(closeout["self_test_ms"], 2):
                    raise ValueError(f"{location} 自测用时与收尾记录不一致")
                finished = True
            elif kind in {"llm_response", "tool_call", "tool_result", "revision_changed",
                          "test_observation", "guardrail_triggered"}:
                if turn is None or step != turn.step:
                    raise ValueError(f"{location} 事件跨轮")
                if kind == "guardrail_triggered":
                    turn.interrupted = True
                elif kind == "llm_response":
                    turn.respond(p, request_limit)
                    for snapshot in first.values():
                        if snapshot["step"] == step:
                            snapshot["response_opportunity"] = True
                    prefix.responses += 1
                    if turn.tools == ["update_plan"]:
                        prefix.plan_streak += 1
                        plan_steps.append(step)
                    else:
                        prefix.plan_streak = 0
                elif kind == "tool_call":
                    turn.call(p)
                    if p["name"] == "run_pytest":
                        args = json.dumps(json.loads(p["arguments_raw"]), sort_keys=True)
                        key = (revision, args)
                        # 只和更早轮次的实际自测比较。相同版本、相同参数仍不能证明环境相同。
                        pending_test = (key, dict(
                            step=step, revision=revision,
                            repeated_revision=tested_revision.get(revision, step) < step,
                            repeated_arguments=tested_args.get(key, step) < step,
                        ))
                elif kind == "tool_result":
                    turn.receipt(p)
                    if p["name"] == "edit_file" and p["ok"]:
                        prefix.first_edit = prefix.first_edit or step
                        revision += 1
                    if p["name"] == "update_plan" and step in plan_steps:
                        plan_receipts.append(step)
                    if p["name"] == "run_pytest":
                        if pending_test is None:
                            raise ValueError(f"{location} 自测缺少对应调用")
                        key, record = pending_test
                        pending_test = None
                        prefix.test_steps.add(step)
                        tests.append(dict(record, duration_ms=p["duration_ms"]))
                        tested_revision.setdefault(revision, step)
                        tested_args.setdefault(key, step)
                elif kind == "revision_changed":
                    if p["revision"] != revision or p["tool"] != "edit_file":
                        raise ValueError(f"{location} 编辑版本与回执不匹配")
                    net_files = p["net_files"]
                elif kind == "test_observation":
                    if not tests or (step, p["revision"], p["duration_ms"]) != (
                            tests[-1]["step"], tests[-1]["revision"], tests[-1]["duration_ms"]):
                        raise ValueError(f"{location} 自测版本或耗时与回执不一致")
    if not finished:
        raise ValueError(f"{path.name} 缺少结束事件")
    expected = [first["logical_half"]["step"]] if "logical_half" in first else []
    if recorded != expected:
        raise ValueError(f"{path.name} 历史半程提醒与前缀复算不一致")
    return dict(responses=prefix.responses, first_edit=prefix.first_edit, net_files=net_files,
                triggers=first, recorded_half_steps=recorded, plan_only_steps=plan_steps,
                plan_only_receipts=plan_receipts, self_tests=tests, read_batches=batches)


def summarize(tasks: dict[str, dict]) -> dict:
    rows = list(tasks.values())
    unchanged = {key for key, row in tasks.items() if row["net_files"] == 0}
    edits = [row["first_edit"] for row in rows if row["first_edit"] is not None]
    tests = [test for row in rows for test in row["self_tests"]]
    batches = [batch for row in rows for batch in row["read_batches"]]
    policies = {}
    for name in POLICIES:
        triggered = {key: row["triggers"][name] for key, row in tasks.items() if name in row["triggers"]}
        reached = {key for key, event in triggered.items() if event["response_opportunity"]}
        policies[name] = dict(
            triggers=len(triggered), opportunities=len(reached),
            unchanged_reached=sorted(reached & unchanged), unchanged_missed=sorted(unchanged - reached),
            changed_reached=sorted(reached - unchanged),
            first_edit_same_turn=sorted(k for k in reached if tasks[k]["first_edit"] == triggered[k]["step"]),
        )
    return dict(
        tasks=len(rows), responses=sum(row["responses"] for row in rows),
        no_net_change=len(unchanged), edited=len(edits), median_first_edit=median(edits) if edits else None,
        plan_only=sum(len(row["plan_only_steps"]) for row in rows),
        plan_only_executed=sum(len(row["plan_only_receipts"]) for row in rows),
        reminders=policies, self_tests=len(tests),
        self_test_ms=round(sum(t["duration_ms"] for t in tests), 2),
        repeated_revision=sum(t["repeated_revision"] for t in tests),
        repeated_arguments=sum(t["repeated_arguments"] for t in tests),
        repeated_revision_ms=round(sum(t["duration_ms"] for t in tests if t["repeated_revision"]), 2),
        repeated_arguments_ms=round(sum(t["duration_ms"] for t in tests if t["repeated_arguments"]), 2),
        read_batches=len(batches), read_calls=sum(b["calls"] for b in batches),
        serial_ms=round(sum(b["serial_ms"] for b in batches), 2),
        ideal_parallel_ms=round(sum(b["longest_ms"] for b in batches), 2),
        wait_upper_bound_ms=round(sum(b["serial_ms"] - b["longest_ms"] for b in batches), 2),
    )


def replay(traces: Path, request_limit: int = 10) -> dict:
    if request_limit < 1:
        raise ValueError("请求上限必须为正")
    tasks, runs = {}, set()
    for path in sorted(traces.glob("*.jsonl")):
        match = TRIAL.fullmatch(path.stem)
        if not match:
            raise ValueError(f"非开发集试次文件名 {path.name}")
        key = match["task"].upper()
        runs.add((match["run"], match["trial"]))
        if len(runs) != 1 or key in tasks or path.resolve().parent != traces.resolve():
            raise ValueError(f"混入其他运行、重复题目或外部文件 {path.name}")
        tasks[key] = replay_trace(path, request_limit)
    if not tasks:
        raise ValueError(f"{traces} 没有开发集轨迹")
    groups = {name: summarize({k: v for k, v in tasks.items() if k.startswith(group)})
              for name, group in (("general", "G"), ("coding", "C"), ("all", ""))}
    return dict(metadata={
        "request_limit": request_limit,
        "scope": "单主循环、每轮一次请求、要求文件改动的开发轨迹。仅按请求前的回执判定，净改动仅用于事后分组。",
        "reminders": "无成功编辑时，比较逻辑半程、请求剩余不超过一半、再要求连续两轮只改计划或已有两轮自测。各取首次。",
        "opportunities": "同轮出现主响应只表示原轨迹存在发送机会，不能推断新提醒送达、采纳或改善结果。",
        "tests": "只计模型主动自测。与先前轮次版本相同或版本和参数均相同只是重测线索，环境与随机性未核实。",
        "timing": "至少两个纯只读动作的完整成功批次。串行耗时减最长项是假设无限并发、无开销且单项耗时不变的上界。",
    }, groups=groups, tasks=tasks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("traces", type=Path)
    parser.add_argument("--request-limit", type=int, default=10)
    args = parser.parse_args()
    print(json.dumps(replay(args.traces, args.request_limit), indent=2, ensure_ascii=False))

"""仅评测固定的 30 道开发题。默认离线预检，只有 --live 可发起模型请求。"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import tempfile

import httpx

import agent_harness
from agent_harness.config import AgentConfig, public_model_id
from agent_harness.evals.runner import BenchmarkTask, run_eval_suite
from agent_harness.loop.llm import OpenAICompatibleLLMClient
from agent_harness.runtime.budget import _payload
from scripts.orchestration_manifest import (
    DEV_IMAGE, DEV_MODEL, DEV_TASKS_DIGEST, ROOT, SCHEDULE,
    checked_tasks, dev_config, first_request, task_evidence, verify_config,
)

WORK = ROOT / ".tmp_sandbox/orchestration/live"
EVALS = WORK.parent / "evals"
PRIVATE = re.compile(
    r"(?i)(?:sk-|gh[pus]_|github_pat_)[\w-]{16,}|-----BEGIN [\w ]*PRIVATE KEY-----|"
    r"[a-z]:[\\/]+(?:users|project|ide)[\\/]+|/(?:home|Users)/|\.env\b|\.tmp_sandbox|"
    r"\.private[\\/]|authorization:\s*bearer|general-holdout|task_[ab]\d\d|"
    r"hidden_tests[\\/]|controls\.json|\bsolutions[\\/]"
)
USAGE = ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")


class Rejected(ValueError):
    """只携带可公开的失败原因。"""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Rejected(reason)


def select_tasks(value: str) -> tuple[str, ...]:
    if value == "all":
        return SCHEDULE
    codes = {name.removeprefix("task_").upper(): name for name in SCHEDULE}
    requested = [item.strip().upper() for item in value.split(",")]
    require(all(code in codes for code in requested), "仅支持 all 或 G01–G24、C01–C06 的逗号分隔列表")
    require(len(set(requested)) == len(requested), "同一批次不能重复选题")
    return tuple(codes[code] for code in requested)


def interleaved(task_ids: tuple[str, ...], groups: tuple[str, ...] = ("baseline",)):
    """每题轮换首发组。当前入口只运行原生基线。"""
    require(bool(groups) and len(groups) == len(set(groups)), "实验组为空或重复")
    for index, name in enumerate(task_ids):
        offset = index % len(groups)
        for group in groups[offset:] + groups[:offset]:
            yield name, group


def run_folder(label: str) -> Path:
    require(bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", label))
            and not PureWindowsPath(label).is_reserved() and not PRIVATE.search(label), "评测标签无效")
    folder = EVALS / label
    require(folder.resolve() == folder and not folder.exists(), "评测目录不可用，请换用全新标签")
    return folder


async def preflight(config: AgentConfig, tasks: list[BenchmarkTask]) -> dict[str, dict]:
    """复用清单中的公开副本、工具权限、首轮消息和 HTTP 字节摘要。"""
    expected = {}
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        for task in tasks:
            baseline = task_evidence(task)["baseline"]
            item, _ = await first_request(task, config, baseline, Path(tmp))
            expected[task.task_id] = item
    return expected


class Transport:
    """只记录 HTTP 请求摘要、状态和用量。不同试次各自绑定首次请求对应的题号。"""

    def __init__(self, folder: Path, expected: dict[str, dict]):
        self.folder, self.expected = folder, expected
        self.prefixes = {item[key]: name for name, item in expected.items() for key in ("bare_digest", "input_digest")}
        require(len(self.prefixes) == 2 * len(expected), "开发题输入摘要重复")
        self.sent: Counter[str] = Counter()
        self.tokens: Counter[str] = Counter()
        self.received: set[str] = set()

    def append(self, filename: str, **row) -> None:
        with (self.folder / filename).open("a", encoding="utf8") as stream:
            row["utc"] = datetime.now(timezone.utc).isoformat()
            stream.write(json.dumps(row, allow_nan=False) + "\n")

    def client(self, config: AgentConfig) -> OpenAICompatibleLLMClient:
        client = OpenAICompatibleLLMClient(config)
        task_id = None

        async def outgoing(request: httpx.Request) -> None:
            nonlocal task_id
            endpoint = config.base_url.rstrip("/") + "/chat/completions"
            require(request.method == "POST" and str(request.url) == endpoint, "请求地址不符")
            body = json.loads(request.content)
            require(set(body) == {"model", "messages", "tools", "temperature", "max_tokens", "thinking"}
                    and body["model"] == DEV_MODEL and body["thinking"] == {"type": "disabled"}
                    and body["temperature"] == 0 and 1 <= body["max_tokens"] <= config.max_output_tokens,
                    "模型请求参数不符")
            require(not PRIVATE.search(json.dumps(body, ensure_ascii=False))
                    and config.api_key.get_secret_value().encode() not in request.content, "请求含私有内容")
            messages = body["messages"]
            name = self.prefixes.get(_payload(messages[:2], body["tools"])[0])
            require(name is not None and task_id in (None, name)
                    and all(m["role"] in {"user", "assistant", "tool"} for m in messages[2:]), "请求与开发题不符")
            wire = dict(bytes=len(request.content), sha256=sha256(request.content).hexdigest())
            if task_id is None:
                require(not self.sent[name] and wire == self.expected[name]["wire"], "首轮请求与预检不符或已运行")
            require(self.sent[name] < config.request_limit, "超过单题物理请求上限")
            task_id = name
            self.sent[name] += 1
            item = request.extensions["dev30"] = f"{name}-{self.sent[name]}"
            self.append("outbound.jsonl", item=item, **wire)

        hooks = client._client._client.event_hooks
        hooks["request"].append(outgoing)
        hooks["response"].append(self.receipt)
        return client

    async def receipt(self, response: httpx.Response) -> None:
        item = response.request.extensions["dev30"]
        require(item not in self.received, "重复的 HTTP 回执")
        row = dict(item=item, http=response.status_code)
        if response.status_code == 200:
            await response.aread()
            data = response.json()
            raw = data.get("usage") or {}
            usage = {key: raw[key] for key in USAGE if type(raw.get(key)) is int}
            self.tokens[item.rsplit("-", 1)[0]] += usage.get("total_tokens", 0)
            finish = (data.get("choices") or [{}])[0].get("finish_reason")
            model = public_model_id(data.get("model"))
            row.update(model=model if model and not PRIVATE.search(model) else None, usage=usage,
                       finish=finish if finish in ("stop", "length", "tool_calls", "content_filter") else None)
        self.append("receipts.jsonl", **row)
        self.received.add(item)


async def evaluate(label: str | None, selection: str, *, live: bool = False) -> dict:
    require(not live or bool(label), "真实运行须指定全新 --label")
    names = select_tasks(selection)
    folder = run_folder(label) if label is not None else WORK
    require(Path(agent_harness.__file__).resolve().parent == ROOT / "src/agent_harness", "请使用项目当前源码")
    require(WORK.resolve() == WORK, "临时目录无效")
    WORK.mkdir(parents=True, exist_ok=True)
    try:
        available = checked_tasks()
    except ValueError as exc:
        raise Rejected("开发题公开输入与登记不符") from exc
    tasks = [available[name] for name, _ in interleaved(names)]
    config = dev_config(WORK)
    expected = await preflight(config, tasks)
    audit = Transport(folder, expected)
    summary = dict(mode="live" if live else "preflight", tasks=names, model=config.model,
                   request_limit=len(names) * config.request_limit, requests=0)
    if not live:
        return summary

    image = subprocess.run(["docker", "image", "inspect", config.docker_image, "--format", "{{.Id}}"],
                           capture_output=True, text=True, timeout=30, check=True)
    require(image.stdout.strip() == DEV_IMAGE, "Docker 镜像与登记不符")
    try:
        base = AgentConfig.from_env(provider="deepseek", env_file=ROOT / ".env")
        config = dev_config(folder / "traces", base=base)
        verify_config(config)
    except ValueError as exc:
        raise Rejected("真实运行配置或费率与登记不符") from exc
    require(config.has_api_key, "缺少 DeepSeek 密钥")
    folder.mkdir(parents=True, exist_ok=False)
    with (folder / "registration.json").open("x", encoding="utf8") as stream:
        json.dump(dict(schedule=names, tasks_digest=DEV_TASKS_DIGEST, first_requests=expected,
                       pricing=config.pricing_digest, model=config.model, image=DEV_IMAGE), stream, indent=2)
    report = await run_eval_suite(
        config=config, tasks=tasks, repeats=1, ab_masking=False, use_mcp=False,
        eval_id=label, output_dir=folder.parent, llm_factory=audit.client, concurrency=2,
        max_consecutive_infra_errors=2,
    )
    require(tuple(trial.task_id for trial in report.trials) == names, "评测未完成，请检查本批次记录")
    require(len(audit.received) == audit.sent.total() and all(
        t.budget and t.budget.physical_requests == audit.sent[t.task_id] and not t.budget.unknown_requests
        and not t.budget.missing_usage_requests and audit.tokens[t.task_id] == t.total_tokens
        for t in report.trials), "请求账本与 HTTP 回执不一致")
    require(not any(t.error for t in report.trials), "存在异常试次，请检查本批次记录")
    return {**summary, "requests": audit.sent.total(), "tokens": sum(t.total_tokens for t in report.trials)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--label", help="真实运行须使用全新目录标签")
    parser.add_argument("--tasks", default="all", help="all 或 G01,C02 等开发题编号")
    parser.add_argument("--live", action="store_true", help="调用 DeepSeek 并使用 Docker 原生验收")
    args, unknown = parser.parse_known_args()
    if unknown:
        parser.error("仅支持 --label、--tasks 和 --live")
    try:
        if args.live:
            tempfile.tempdir = str(WORK)
            for key in ("TMPDIR", "TMP", "TEMP"):
                os.environ[key] = str(WORK)
        print(json.dumps(asyncio.run(evaluate(args.label, args.tasks, live=args.live))))
    except Rejected as exc:
        parser.error(str(exc))
    except Exception as exc:
        # 原始异常可能含环境配置、完整路径或题目正文，CLI 只显示错误类型。
        parser.error(f"评测失败 ({type(exc).__name__})")


if __name__ == "__main__":
    main()

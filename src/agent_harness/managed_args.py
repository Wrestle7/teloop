"""本机托管命令定义。构造帮助时只加载普通 CLI 已有的模块。"""
from __future__ import annotations

import argparse
from pathlib import Path
import json

from agent_harness.closeout import CloseoutConfig
from agent_harness.config import LLMProvider, public_model_id
from agent_harness.tools.permissions import PYTEST_SCOPES


def model_id(value: str) -> str:
    if not public_model_id(value):
        raise argparse.ArgumentTypeError("请提供模型 ID，禁止传入地址、路径或凭据")
    return value


def add_model_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--provider", choices=[p.value for p in LLMProvider], default=argparse.SUPPRESS)
    parser.add_argument("--model", type=model_id, default=argparse.SUPPRESS, help="选择已配置提供方的模型 ID")


def read_closeout(args: argparse.Namespace) -> CloseoutConfig:
    source = getattr(args, "requirements", None)
    items = json.loads(source.read_text(encoding="utf-8-sig")) if source else ()
    if source and (not isinstance(items, list) or not items):
        raise ValueError("--requirements 应为非空 JSON 数组")
    return CloseoutConfig(hint=args.completion_hint, coverage=args.coverage or args.early_coverage or source is not None,
                          early_coverage=args.early_coverage, budget=args.tail_budget, requirements=items)


def add_managed(subparsers) -> None:
    parser = subparsers.add_parser("managed", help="通过同机已授权服务管理任务、审批、交付和经验")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="服务的本机 HTTP 地址")
    parser.add_argument("--credential-path", type=Path, default=Path("runs/.private/cli.token"),
                        help="服务创建的私有凭据文件，禁止传明文")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pair", help="签发一次性浏览器配对码，签发后旧码失效")
    capabilities = commands.add_parser("capabilities", help="仓库、模型、工具和预算上限")
    capabilities.add_argument("--probe-mcp", action="store_true", help="实际发现已登记的 MCP 工具")
    commands.add_parser("lessons", help="列出可审阅的项目经验")
    review = commands.add_parser("review-lesson", help="按版本批准、驳回或停用一条经验")
    review.add_argument("lesson_id")
    review.add_argument("--action", dest="decision", choices=["approve", "reject", "disable"], required=True)
    review.add_argument("--version", type=int, required=True)
    listing = commands.add_parser("list", help="按根任务列出最新尝试")
    listing.add_argument("--limit", type=int, default=20)
    create = commands.add_parser("create", help="用受控仓库别名和独立幂等键创建任务")
    create.add_argument("--repo", "--repo-alias", dest="repo_alias", required=True, help="已登记的别名")
    task = create.add_mutually_exclusive_group(required=True)
    task.add_argument("--task")
    task.add_argument("--task-file", type=Path, help="从 UTF-8 文本读取完整任务")
    create.add_argument("--key", required=True, help="同一意图重试应复用此键，不同任务使用不同键")
    add_model_flags(create)
    create.add_argument("--mode", choices=["eval", "dev"], default="eval")
    create.add_argument("--sandbox", dest="sandbox_mode", choices=["local", "docker"])
    create.add_argument("--max-steps", type=int)
    create.add_argument("--max-requests", type=int)
    create.add_argument("--max-cost-usd", type=float)
    create.add_argument("--max-output-tokens", type=int)
    for flag in ("masking", "plan", "memory", "lessons"):
        create.add_argument("--" + flag, dest="enable_" + flag, action=argparse.BooleanOptionalAction,
                            help="控制" + {"masking": "历史折叠", "plan": "计划工具", "memory": "项目规则和经验",
                                         "lessons": "经验召回，关闭时仍保留项目规则"}[flag])
    for flag in ("explore", "explore-evidence", "explore-team", "review-diff"):
        create.add_argument("--" + flag, action=argparse.BooleanOptionalAction)
    create.add_argument("--use-mcp", action="store_true", help="内置只读 MCP")
    create.add_argument("--mcp-server", dest="mcp_servers", action="append", help="额外的已登记只读服务 ID，可重复")
    create.add_argument("--pytest-scope", dest="pytest_scopes", choices=sorted(PYTEST_SCOPES), action="append",
                        help="仅自动批准此目的，可重复。未选的检查仍需逐项授权")
    create.add_argument("--auto-approve-pytest", action="store_true", help="仅预授权 self_test")
    create.add_argument("--allow-commands", action="store_true",
                        help="开发模式下自动批准受控 Docker 命令，需同时预授权自测")
    create.add_argument("--requirements", type=Path, help="导入公开需求 JSON 数组并开启逐项验收")
    create.add_argument("--completion-hint", action="store_true", help="通过自测后核验并提示收尾")
    create.add_argument("--coverage", action="store_true", help="开启逐项核验")
    create.add_argument("--early-coverage", action="store_true", help="首次编辑后检查逐项覆盖")
    create.add_argument("--tail-budget", choices=["off", "fixed", "adaptive"], default="off")
    for name, label in (
        ("status", "查询指定尝试、历史、配置、费用与验收"), ("events", "按序号补读一页事件"),
        ("watch", "从已确认序号之后订阅 SSE，断开不会取消任务"), ("cancel", "请求取消"),
        ("resume", "恢复为新尝试，使用返回的新 ID 订阅"), ("decide", "按代次、状态版本和审批 ID 决定"),
        ("resolve", "核对执行或计费未知的操作"), ("finalize", "仅补交付和登记"),
        ("download", "核验 SHA-256 并独占下载登记产物"), ("preview", "预演补丁并保留短期私有确认"),
        ("apply", "明确确认本次预演并写回"), ("propose", "从指定任务提取待审阅的经验"),
    ):
        sub = commands.add_parser(name, help=label)
        sub.add_argument("run_id")
        if name in {"events", "watch"}:
            sub.add_argument("--after", type=int, default=0, help="当前尝试最后已确认的事件序号")
            sub.add_argument("--limit", type=int, default=100 if name == "events" else None)
        if name in {"cancel", "resume", "decide", "resolve", "finalize"}:
            sub.add_argument("--state-version", type=int, required=True)
        if name in {"decide", "resolve"}:
            sub.add_argument("--generation", type=int, required=True)
        if name == "resume":
            sub.add_argument("--key", required=True)
        if name == "decide":
            sub.add_argument("--approval-id", required=True)
            choice = sub.add_mutually_exclusive_group(required=True)
            choice.add_argument("--allow", dest="allow", action="store_true")
            choice.add_argument("--deny", dest="allow", action="store_false")
        if name == "resolve":
            sub.add_argument("--op-id", required=True)
            sub.add_argument("--action", dest="decision", choices=["retry", "terminate", "discard"], required=True)
        if name in {"download", "preview", "apply"}:
            sub.add_argument("--artifact-id", required=True)
        if name == "download":
            sub.add_argument("--out", type=Path, required=True)
        if name == "apply":
            sub.add_argument("--preview-id", required=True, help="本地预演编号，不接收服务器令牌原文")
            sub.add_argument("--confirm", action="store_true", required=True)

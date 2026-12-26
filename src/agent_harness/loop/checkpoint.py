from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Literal

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from agent_harness.closeout import CloseoutState
from agent_harness.config import AgentConfig
from agent_harness.loop.llm import LLMResponse
from agent_harness.plan import PlanChangeSummary, PlanItem, PlanState
from agent_harness.sandbox.patch import checked_path
from agent_harness.sandbox.workspace import SandboxWorkspace
from agent_harness.schemas import BudgetState

ReadTarget = tuple[str, tuple[int, int] | None]


class Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[dict[str, Any]]
    turns: list[tuple[str, ...]]
    reads: list[list[ReadTarget] | None]
    plan_only: int
    ranges: dict[str, list[tuple[int, int]]]
    redundant: dict[str, int]
    rejections: int
    failed_calls: set[str]
    edited: bool
    failures: list[tuple[tuple[str, str, str], int]]
    closeout: CloseoutState | None = None


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    run_id: str
    task: str
    binding: str
    state: Literal["ready", "pending", "finished"]
    budget: BudgetState
    cursor: Cursor
    response: LLMResponse | None = None
    items: list[PlanItem] = Field(default_factory=list)
    history: list[PlanChangeSummary] = Field(default_factory=list)
    replan_reason: str | None = None
    files: dict[str, str]
    stop: str | None = None


def _sha(payload: bytes) -> str:
    return sha256(payload).hexdigest()


def load_snapshot(path: Path) -> Snapshot:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or not isinstance(data.get("payload"), str):
        raise ValueError("检查点格式无效")
    raw = data["payload"].encode("utf8")
    if _sha(raw) != data.get("sha256"):
        raise ValueError("检查点校验失败")
    state = Snapshot.model_validate_json(raw)
    if (state.response is not None) != (state.state == "pending"):
        raise ValueError("检查点阶段与待处理响应不一致")
    return state


def _save(path: Path, state: Snapshot) -> None:
    content = state.model_dump_json()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".checkpoint-", mode="w",
                                     encoding="utf8", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(dict(sha256=_sha(content.encode("utf8")), payload=content),
                      out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(tmp, path)
        finally:
            out.close()
            tmp.unlink(missing_ok=True)


class Checkpoint:
    """检查点只在宿主机持有。每次恢复从新的隔离副本重建上个完整轮次。"""

    def __init__(self, path: Path, box: SandboxWorkspace, *, resume: bool):
        self.path = path.resolve()
        if self.path.is_relative_to(box.root):
            raise ValueError("检查点不能位于模型的工作目录内")
        source = box.source_repo.resolve()
        if self.path.is_relative_to(source) and self.path.relative_to(source).parts[:1] != ("runs",):
            raise ValueError("检查点请放在源仓库之外或其 runs 子目录内")
        if self.path.is_dir():
            raise ValueError("检查点需要文件路径")
        self.box = box
        self.resume = resume
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(str(self.path) + ".lock", timeout=0)
        self.binding = ""

    def start(self, task: str, config: AgentConfig, tools: list[dict[str, Any]],
              initial_messages: list[dict[str, Any]], plan: PlanState | None) -> Snapshot | None:
        if not self.lock.is_locked:
            raise RuntimeError("检查点未加锁")
        if not self.resume and self.path.exists():
            raise FileExistsError("检查点已存在，续跑请使用 --resume")
        files = {p.relative_to(self.box.root).as_posix(): _sha(p.read_bytes())
                 for p in sorted(self.box.root.rglob("*")) if p.is_file()}
        # 凭据、真实 URL、系统环境和整个仓库的原文均不落盘。
        settings = config.model_dump(mode="json", exclude={"profiles", "trace_dir"})
        if config.max_output_tokens is None:
            settings.pop("max_output_tokens")  # 未限制模型输出时兼容原有快照。
        if not config.closeout.enabled:
            settings.pop("closeout")  # 旧检查点没有此项，关闭策略时沿用原绑定。
        elif not config.closeout.early_coverage:
            settings["closeout"].pop("early_coverage")  # 兼容首次编辑检查引入前的指纹。
        info = dict(root=str(self.box.source_repo.resolve()), model=config.model, config=settings,
                    messages=initial_messages, tools=tools, files=files, sandbox=self.box.mode)
        self.binding = _sha(json.dumps(info, sort_keys=True).encode("utf8"))
        if not self.resume:
            return None
        state = load_snapshot(self.path)
        if state.state == "finished":
            raise ValueError(f"任务已经结束 {state.stop}，拒绝重复执行")
        if state.binding != self.binding or state.task != task:
            raise ValueError("仓库内容、任务或模型与工具配置发生变化，拒绝混用检查点")
        if plan is not None:
            plan.items = state.items
            plan.history = state.history
            plan.version = len(state.history)
            plan.last_replan_reason = state.replan_reason
        for rel, text in state.files.items():
            path = checked_path(self.box.root, rel)
            before = path.read_bytes() if path.exists() else None
            path.parent.mkdir(exist_ok=True, parents=True)
            data = text.encode("utf8")
            path.write_bytes(data)
            self.box.changes[rel] = (before, data)
        return state

    def save(self, task: str, run_id: str, budget: BudgetState, cursor: Cursor,
             plan: PlanState | None, response: LLMResponse | None = None,
             stop: str | None = None) -> None:
        if not self.binding or not self.lock.is_locked:
            raise RuntimeError("检查点未启动")
        snapshot = Snapshot(
            task=task, run_id=run_id, budget=budget, cursor=cursor, binding=self.binding,
            files={k: after.decode("utf8") for k, (_, after) in self.box.changes.items()},
            items=plan.items if plan else [], history=plan.history if plan else [],
            replan_reason=plan.last_replan_reason if plan else None,
            state="finished" if stop else ("pending" if response else "ready"),
            response=response, stop=stop,
        )
        _save(self.path, snapshot)

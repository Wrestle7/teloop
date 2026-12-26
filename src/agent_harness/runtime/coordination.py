"""一次并行只读调查、固定汇合和主循环内的一次变更复核。"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from agent_harness.loop.errors import ErrorCategory, RetryPolicy, classify_llm_exception, confirmed_unbilled
from agent_harness.loop.evidence import advice_metrics
from agent_harness.loop.explorer import exploration_tools
from agent_harness.loop.llm import LLMClient
from agent_harness.runtime.budget import BudgetExceeded, BudgetLedger, RequestUncertain
from agent_harness.sandbox.candidate import CandidateDrift, freeze_candidate
from agent_harness.tools.registry import ToolRegistry
from agent_harness.trace import JsonlTraceWriter

if TYPE_CHECKING:
    from agent_harness.loop.completion import CompletionController


BRANCHES = ("explore_a", "explore_b")


async def run_siblings(run_id: str, nodes: list[str], worker: Callable[[str], Awaitable[None]]) -> None:
    """任一不可降级的异常停止同组派发，返回前等到所有分支释放资源。"""
    tasks = [asyncio.create_task(worker(n), name=f"{run_id}-{n}") for n in nodes]
    try:
        await asyncio.gather(*tasks)
    finally:
        # gather 本身不会在一个节点失败时回收其他节点。
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Coordinator:
    """仅调度已登记节点。各路独立更新工作进度，同一事件循环同步发布整份快照。"""

    def __init__(self, *, task: str, registry: ToolRegistry, ledger: BudgetLedger,
                 llm: LLMClient, retry: RetryPolicy, trace: JsonlTraceWriter,
                 save: Callable[[], None], hint: str = ""):
        self.task, self.registry, self.workspace = task, registry, registry.workspace
        self.ledger, self.config, self.llm = ledger, ledger.config, llm
        self.retry, self.trace, self.save, self.hint = retry, trace, save, hint
        if ledger.coordination is None:
            ledger.coordination = {"version": 1}
        self.state = ledger.coordination
        if self.state.get("version") != 1:
            raise ValueError("无法恢复本版本的协作进度")
        self.main_started = False
        self.main_dependencies = (
            ["join"] if self.config.explore_team else
            ["explorer"] if self.config.explore or self.config.explore_evidence else []
        )

    def _event(self, node: str, status: str, reason: str, *, result: dict | None = None,
               event: str | None = None, revision: int = 0) -> None:
        depends = {"main": self.main_dependencies, "join": list(BRANCHES), "review": ["main"]}
        kind = event or {"running": "node_started", "skipped": "node_skipped",
                         "degraded": "node_degraded"}.get(status, "node_finished")
        payload = {"revision": revision, **advice_metrics(result or {}), "node": node,
                   "depends_on": depends.get(node, []), "status": status, "reason": reason,
                   **self.ledger.node_usage(node)}
        digest = (result or {}).get("candidate_digest")
        if digest:
            payload["candidate_digest"] = digest
        self.trace.write_event(step=self.ledger.budget.steps_used, event_type=kind, payload=payload)

    def _child_trace(self, node: str) -> JsonlTraceWriter:
        return JsonlTraceWriter(self.trace.trace_dir / "exploration", f"{self.trace.run_id}-{node}")

    def _check_tree(self, digest: str) -> None:
        if freeze_candidate(self.workspace).digest != digest:
            raise CandidateDrift(["."])

    def _admission(self) -> str | None:
        if self.workspace is None:
            return "no_workspace"
        if not exploration_tools(self.registry).list_specs():
            return "no_readonly_tools"
        try:
            self.ledger.assistant_admission("explore_a")
        except BudgetExceeded as exc:
            return exc.reason
        return None

    def _degrade(self, exc: Exception) -> dict:
        if isinstance(exc, BudgetExceeded):
            reason, status = exc.reason, "skipped"
        elif confirmed_unbilled(exc) and classify_llm_exception(exc) == ErrorCategory.TRANSIENT_RETRY:
            reason, status = "transient_error", "degraded"
        else:
            raise exc
        return {"status": status, "reason": reason, "done": True, "summary": "", "evidence": []}

    async def _branch(self, node: str) -> None:
        from agent_harness.loop.explorer import explore_branch

        work = self.state["branches"][node]
        if "result" in work:
            return
        self._event(node, "running", "resume" if work.get("progress") else "start")
        digest = self.state["baseline"]

        def save_progress():
            self._check_tree(digest)
            self.save()

        try:
            result = await explore_branch(
                node=node, task=self.task, registry=exploration_tools(self.registry),
                workspace=self.workspace, llm=self.llm, config=self.config, trace=self._child_trace(node),
                retry=self.retry, ledger=self.ledger, state=work.setdefault("progress", {}),
                save=save_progress, hint=self.hint, revision=0,
            )
        except asyncio.CancelledError:
            self._event(node, "cancelled", "cancelled")
            raise
        except RequestUncertain:
            # 等待已经发出的另一条请求归账。它可能正完成用户批准的重发。
            self._event(node, "needs_reconciliation", "request_unknown")
            return
        except Exception as exc:
            try:
                result = self._degrade(exc)
            except Exception:
                self._event(node, "failed", type(exc).__name__)
                raise
        if any(n == node for n, _ in self.ledger.unresolved_nodes.values()):
            self._event(node, "needs_reconciliation", "request_unknown")
            return
        self._check_tree(digest)
        work.clear()
        work["result"] = result
        self.save()
        self._event(node, result["status"], result["reason"], result=result)

    async def investigate(self) -> None:
        if not self.config.explore_team or "joined" in self.state:
            return
        from agent_harness.loop.explorer import merge_branches

        if "branches" not in self.state:
            reason = self._admission()
            if reason:
                self.state["joined"] = {"status": "skipped", "reason": reason, "revision": 0}
                self.save()
                for node in (*BRANCHES, "join"):
                    self._event(node, "skipped", reason)
                self._event("join", "skipped", reason, event="team_joined")
                return
            self.state.update(baseline=freeze_candidate(self.workspace).digest,
                              branches={n: {} for n in BRANCHES})
            self.save()
        self._check_tree(self.state["baseline"])
        branches = self.state["branches"]
        if set(branches) != set(BRANCHES):
            raise ValueError("调查节点与已保存的依赖不一致")
        remaining = [n for n in BRANCHES if "result" not in branches[n]]
        if self.ledger.unresolved:
            approved = {n for n, _ in self.ledger.authorized_nodes.values()}
            # 仅让原输入重放。未批准的未知节点不会被另一分支带动。
            await run_siblings(self.trace.run_id, [n for n in remaining if n in approved], self._branch)
            if self.ledger.unresolved:
                raise RequestUncertain(self.ledger.unresolved[0], self.ledger.budget)
            remaining = [n for n in remaining if "result" not in branches[n]]
        if remaining:
            await run_siblings(self.trace.run_id, remaining, self._branch)
        if self.ledger.unresolved:
            raise RequestUncertain(self.ledger.unresolved[0], self.ledger.budget)
        self._check_tree(self.state["baseline"])
        self._event("join", "running", "branches_ready")
        results = {node: branches[node]["result"] for node in BRANCHES}
        joined = merge_branches(results, self.workspace, 0)
        joined["candidate_digest"] = self.state["baseline"]
        self.state["joined"] = joined
        self.save()
        for event in (None, "team_joined"):
            self._event("join", joined["status"], joined["reason"], result=joined, event=event)

    def start_main(self, *, resumed: bool, revision: int) -> None:
        self.main_started = True
        self._event("main", "running", "resume" if resumed else "start", revision=revision)

    def finish_main(self, status: str, reason: str, *, revision: int = 0) -> None:
        if not self.main_started:
            return
        self.main_started = False
        if self.config.review_diff and "review_result" not in self.state and status == "completed":
            for event in (None, "review_finished"):
                self._event("review", "skipped", "no_eligible_round", event=event, revision=revision)
        self._event("main", status, reason, revision=revision)

    def queue_review(self, step: int) -> bool:
        if not self.config.review_diff or self.state.get("review_result", {}).get("done"):
            return False
        self.state["pending_review"] = step
        self.save()
        return True

    async def review(self, completion: CompletionController) -> None:
        if "pending_review" not in self.state:
            return
        from agent_harness.loop.review import review_diff

        step = self.state["pending_review"]
        revision = completion.state.revision
        self._event("review", "running", "check_eligibility", revision=revision)
        try:
            if self.workspace is None:
                result = {"status": "skipped", "reason": "no_workspace", "done": True}
            else:
                digest = freeze_candidate(self.workspace).digest
                result = await review_diff(
                    task=self.task, workspace=self.workspace, llm=self.llm, config=self.config,
                    trace=self._child_trace("review"), retry=self.retry, ledger=self.ledger,
                    state=self.state.setdefault("review_progress", {}), save=self.save,
                    completion=completion, step=step,
                )
                self._check_tree(digest)
                result["candidate_digest"] = digest
        except asyncio.CancelledError:
            self._event("review", "cancelled", "cancelled", revision=revision)
            raise
        except RequestUncertain:
            self._event("review", "needs_reconciliation", "request_unknown", revision=revision)
            raise
        except Exception as exc:
            try:
                result = self._degrade(exc)
            except Exception:
                self._event("review", "failed", type(exc).__name__, revision=revision)
                raise
        if self.ledger.unresolved:
            raise RequestUncertain(self.ledger.unresolved[0], self.ledger.budget)
        result["revision"] = revision
        self.state["review_result"] = result
        if result["done"]:
            self.state.pop("review_progress", None)
        self.state.pop("pending_review")
        completion.confirmed_public.clear()
        self.save()
        for event in (None, "review_finished"):
            self._event("review", result["status"], result["reason"], result=result, event=event)

    def messages(self, messages: list[dict], revision: int) -> list[dict]:
        from agent_harness.context.manager import with_advice

        if self.workspace is None:
            return messages
        return with_advice(messages, revision=revision, workspace=self.workspace,
                           exploration=self.state.get("joined") or self.ledger.explorer_advice,
                           review=self.state.get("review_result"))

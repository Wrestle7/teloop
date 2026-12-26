"""可序列化的交付策略与证据。运行时不依赖评测器或隐藏用例。"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, field_validator, model_serializer, model_validator


class Requirement(BaseModel):
    """显式测试映射由任务提供方维护，模型没有修改映射或自行勾选通过的工具。"""
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")
    text: str = Field(min_length=1, max_length=240)
    tests: tuple[str, ...] = Field(default=(), max_length=8)
    instances: tuple[str, ...] = ()

    @field_validator("tests")
    @classmethod
    def public_nodes(cls, nodes: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(nodes)) != len(nodes):
            raise ValueError("同一需求不能重复引用相同测试")
        for node in nodes:
            # 仅接受相对路径下的单测函数，不把外来字符串当作 pytest 选项或任意命令。
            path, _, name = node.partition("::")
            if (len(node) > 240 or not re.fullmatch(r"(?:[\w-]+/)*test_\w+\.py", path)
                    or not re.fullmatch(r"test_\w+", name) or path.startswith("-")
                    or "hidden_tests" in path.lower().split("/")):
                raise ValueError("仅支持公开 test_*.py::test_* 的相对路径")
        return nodes

    @model_validator(mode="after")
    def validate_instances(self) -> Requirement:
        # 实例 ID 仅用于核对报告，永远不作为 pytest 命令参数。
        if not self.instances:
            return self
        if len(set(self.instances)) != len(self.instances):
            raise ValueError("预期测试实例不得重复")
        for identity in self.instances:
            node, bracket, _ = identity.partition("[")
            if (node not in self.tests or (bracket and not identity.endswith("]"))
                    or any(c in identity for c in "\x00\r\n")):
                raise ValueError("预期测试实例必须属于已登记的公开函数")
        for node in self.tests:
            instances = self.expected(node)
            if not instances or (node in instances and len(instances) > 1):
                raise ValueError("请为每个公开函数提供完整且一致的实例")
        return self

    def expected(self, node: str) -> tuple[str, ...]:
        return tuple(sorted(name for name in self.instances if name.partition("[")[0] == node))

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        # 保留旧清单的原始序列化和对应检查点绑定。
        data = handler(self)
        if not self.instances:
            data.pop("instances", None)
        return data


class CloseoutConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    hint: bool = False
    coverage: bool = False
    early_coverage: bool = False
    budget: Literal["off", "fixed", "adaptive"] = "off"
    requirements: tuple[Requirement, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def validate_items(self) -> CloseoutConfig:
        if self.early_coverage and not self.coverage:
            raise ValueError("首次编辑检查需要开启需求覆盖")
        if self.requirements and not self.coverage:
            raise ValueError("有需求清单时须启用需求覆盖")
        if len({r.id for r in self.requirements}) != len(self.requirements):
            raise ValueError("需求编号必须唯一")
        if len({n for r in self.requirements for n in r.tests}) > 32:
            raise ValueError("每任务最多 32 个公开测试节点")
        expected: dict[str, tuple[str, ...]] = {}
        for item in self.requirements:
            for node in item.tests:
                instances = item.expected(node)
                if expected.setdefault(node, instances) != instances:
                    raise ValueError("同一公开函数的预期测试实例必须一致")
        return self

    @property
    def enabled(self) -> bool:
        return self.hint or self.coverage or self.budget != "off"

    def checklist(self, task: str) -> tuple[Requirement, ...]:
        if not self.coverage:
            return ()
        if self.requirements:
            return self.requirements
        # 无显式映射时只提取原文，不猜测一个测试能覆盖哪些需求。
        lines = (s.strip() for s in re.split(r"[\n。；]+", task))
        parts = [s for s in lines if s]
        return tuple(Requirement(id=f"R{i+1}", text=s if len(s) <= 240 else s[:239] + "…")
                     for i, s in enumerate(parts[:16]))


Status = Literal["pending", "unverified", "verified", "failed"]


class NodeCheck(BaseModel):
    """每个公开函数的原始观测值，保留重复实例和运行顺序。"""
    model_config = ConfigDict(extra="forbid", frozen=True)
    node: str
    reason: str
    expected: tuple[str, ...] = ()
    observed: tuple[tuple[str, str], ...] = ()
    attempts: int = Field(default=0, ge=0)
    baseline_checked: bool = False
    tampered_files: tuple[str, ...] = ()
    duration_ms: float = Field(default=0, ge=0)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: int = Field(ge=0)
    step: int = Field(ge=0)
    status: Status
    tests: tuple[str, ...] = ()
    reason: str = ""
    checks: tuple[NodeCheck, ...] = ()
    checked_at: str | None = None
    candidate_digest: str | None = None
    baseline_digest: str | None = None
    changes_digest: str | None = None
    tests_digest: str | None = None
    environment_digest: str | None = None
    mapping_digest: str | None = None


class CloseoutState(BaseModel):
    """每个成功的写操作产生一个新版本。只保留当前证据，历史证据留在 Trace。"""
    model_config = ConfigDict(extra="forbid")
    revision: int = 0
    last_edit: int | None = None
    net_files: int | None = None
    early_checked: bool = False
    invalid_answers: int = 0
    public: bool | None = None
    last_public_step: int | None = None
    evidence: dict[str, Evidence] = Field(default_factory=dict)
    checked: bool = False
    review_done: bool = False
    announced: bool = False
    last_budget_phase: str = ""
    targeted_ok: bool = False
    last_test_failed: bool = False
    hint_count: int = 0
    budget_count: int = 0
    board_count: int = 0
    coverage_runs: int = 0
    proactive_runs: int = 0
    public_runs: int = 0
    verifier_ms: float = 0
    self_test_ms: float = 0
    final_public: bool | None = None
    final_reason: str | None = None
    final_purpose: Literal["submission", "limit"] | None = None
    candidate_digest: str | None = None
    public_denied: bool = False
    tampered_files: list[str] = Field(default_factory=list)
    submissions: int = 0
    rejected: int = 0

    def invalidate(self, step: int) -> None:
        self.revision += 1
        self.last_edit = step
        self.net_files = None
        self.public = self.last_public_step = None
        self.final_public = self.final_reason = None
        self.final_purpose = None
        self.candidate_digest = None
        self.public_denied = False
        self.tampered_files.clear()
        self.evidence.clear()
        self.checked = self.review_done = self.announced = False
        self.last_budget_phase = ""
        self.targeted_ok = self.last_test_failed = False

    def revoke_evidence(self, reason: str, files: list[str]) -> None:
        """工作副本已不再对应原候选。原始检查和通过范围仍保留在历史事件中。"""
        self.candidate_digest = None
        self.final_public = self.public = False
        self.final_reason = reason
        self.tampered_files = list(files)
        self.checked = self.announced = self.targeted_ok = False
        self.last_test_failed = True
        self.evidence = {
            key: Evidence(revision=self.revision, step=item.step, status="unverified",
                          tests=item.tests, reason=reason if item.tests else "manual")
            for key, item in self.evidence.items()
        }

    def observe_public(self, passed: bool, step: int) -> None:
        self.public = passed
        self.last_public_step = step
        self.last_test_failed = not passed

    def _verified(self, item: Evidence) -> bool:
        return (item.status == "verified" and item.revision == self.revision
                and (self.candidate_digest is None or self.candidate_digest == item.candidate_digest))

    @property
    def verified(self) -> int:
        return sum(self._verified(e) for e in self.evidence.values())

    @property
    def gaps(self) -> list[str]:
        # 没有关联测试的条目只做披露，不能假装已经通过，也不无限拒绝提交。
        return [k for k, e in self.evidence.items() if e.tests and not self._verified(e)]

    @property
    def acceptance_reason(self) -> str | None:
        """公开终检与必验清单分别留档，到限复核不构成正式交卷。"""
        if self.public_denied:
            return "permission_denied"
        if self.final_public is not True:
            return self.final_reason
        gaps = [self.evidence[key] for key in self.gaps]
        if gaps:
            reasons = {check.reason for item in gaps for check in item.checks}
            for reason in ("test_tampered", "candidate_drift", "permission_denied", "pytest_environment", "timeout"):
                if reason in reasons:
                    return "pytest_timeout" if reason == "timeout" else reason
            return "stale_evidence" if gaps[0].status == "verified" else gaps[0].reason or "requirement_failed"
        return "accepted" if self.final_purpose == "submission" else "verified_without_submission"

    @property
    def accepted(self) -> bool | None:
        reason = self.acceptance_reason
        if reason in {None, "verified_without_submission"}:
            return None
        return reason == "accepted"

    @property
    def phase(self) -> Literal["focus", "repair", "verify", "deliver"]:
        """只判定当前下一步。允许提示交卷并不代表已经完成了独立验收。"""
        if self.public is False or self.last_test_failed or (self.checked and self.gaps):
            return "repair"
        if self.last_edit is None or self.net_files == 0:
            return "focus"
        if self.public is True and not self.public_denied and not self.gaps:
            return "deliver"
        return "verify"


class BudgetAdvice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    phase: Literal["focus", "repair", "verify", "deliver"]
    remaining: int
    affordable: int
    reserve: int


def budget_advice(mode: str, state: CloseoutState, remaining: int, spent: float,
                  limit: float, responses: int) -> BudgetAdvice | None:
    """仅软提示，不禁止最后一步修改，也不增加总步数。费用按已收到响应的平均值预测。"""
    if mode == "off" or remaining <= 0:
        return None
    affordable = remaining
    if mode == "adaptive" and spent > 0 and responses > 0:
        affordable = min(remaining, max(1, int((limit - spent) * responses / spent)))
    phase = state.phase
    reserve = {"repair": 4, "deliver": 2, "focus": 6, "verify": 3}[phase]
    if mode == "fixed":
        reserve = 3
    if affordable > reserve:
        return None
    return BudgetAdvice(phase=phase, remaining=remaining, affordable=affordable, reserve=reserve)

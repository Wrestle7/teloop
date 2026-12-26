"""工具三级权限门控（只读 / 工作区写入 / 高危确认）。

设计原则（Fail-Closed 默认关门保安全）：
- READ_ONLY：只看不改，直接放行。
- WORKSPACE_WRITE：受沙盒路径白名单约束，默认放行，并预留写保护钩子（用于后续禁止修改测试文件）。
- HIGH_RISK：会执行外部代码或产生不可逆影响，默认必须显式确认；
  无输入（EOF）、直接回车（[y/N]）或确认超时一律按拒绝处理，绝不崩溃也不静默放行。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict


WriteGuardFn = Callable[[str, dict[str, Any]], str | None]
PYTEST_SCOPES = frozenset({"self_test", "submission", "proactive", "limit", "requirement_coverage", "review"})


def execution_purpose(name: str, args: dict[str, Any]) -> str:
    """自测来自强类型工具参数。其余目的只能由执行器在独立验收时指定。"""
    if name == "run_pytest":
        purpose = args.get("purpose", "self_test")
        if purpose not in PYTEST_SCOPES:
            raise ValueError("托管任务不允许此测试目的")
        return purpose
    if name == "run_command":
        return "command"
    raise ValueError("托管任务未登记该高风险工具")


class PermissionLevel(StrEnum):
    """工具权限三级分类。"""

    READ_ONLY = "read_only"
    WORKSPACE_WRITE = "workspace_write"
    HIGH_RISK = "high_risk"


class PermissionDecision(BaseModel):
    """权限门控的单次审批裁决。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    reason: str = ""
    requires_confirmation: bool = False


class PermissionPolicy(Protocol):
    """可插拔的权限策略接口（交互终端 / 批量评测 / 全拒绝均可注入）。"""

    async def authorize(
        self,
        tool_name: str,
        level: PermissionLevel,
        args: dict[str, Any],
    ) -> PermissionDecision:
        """裁决指定工具调用是否允许执行。"""
        ...


class InteractivePermissionPolicy:
    """面向人机交互终端的默认权限策略（高危操作需人工显式确认）。"""

    def __init__(
        self,
        *,
        input_fn: Callable[[str], str] = input,
        confirm_timeout_sec: float | None = 60.0,
        write_guard: WriteGuardFn | None = None,
    ) -> None:
        self.input_fn = input_fn
        self.confirm_timeout_sec = confirm_timeout_sec
        self.write_guard = write_guard

    async def authorize(
        self,
        tool_name: str,
        level: PermissionLevel,
        args: dict[str, Any],
    ) -> PermissionDecision:
        if level == PermissionLevel.READ_ONLY:
            return PermissionDecision(allowed=True, reason="只读工具直通放行")

        if level == PermissionLevel.WORKSPACE_WRITE:
            if self.write_guard is not None:
                deny_reason = self.write_guard(tool_name, args)
                if deny_reason:
                    return PermissionDecision(allowed=False, reason=deny_reason)
            return PermissionDecision(allowed=True, reason="沙盒工作区内写入受控放行")

        # HIGH_RISK：必须显式确认（Fail-Closed）
        prompt = (
            f"\n[高危权限确认] Agent 请求执行 {tool_name}，参数={args}\n"
            "是否允许执行？[y/N]: "
        )
        try:
            if self.confirm_timeout_sec is not None:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(self.input_fn, prompt),
                    timeout=self.confirm_timeout_sec,
                )
            else:
                raw = await asyncio.to_thread(self.input_fn, prompt)
        except asyncio.TimeoutError:
            return PermissionDecision(
                allowed=False,
                reason=f"等待用户确认超时（>{self.confirm_timeout_sec}s），默认拒绝执行",
                requires_confirmation=True,
            )
        except EOFError:
            return PermissionDecision(
                allowed=False,
                reason="非交互环境无可用输入（EOF），高危操作默认拒绝执行",
                requires_confirmation=True,
            )

        if raw.strip().lower() in {"y", "yes"}:
            return PermissionDecision(
                allowed=True,
                reason="用户已显式确认放行",
                requires_confirmation=True,
            )

        return PermissionDecision(
            allowed=False,
            reason="用户拒绝了本次高危操作执行",
            requires_confirmation=True,
        )


class AutoApprovePolicy:
    """面向批量自动化评测的受控放行策略（仅放行显式白名单内的高危工具）。"""

    def __init__(
        self,
        *,
        allowed_high_risk_tools: frozenset[str] = frozenset({"run_pytest"}),
        write_guard: WriteGuardFn | None = None,
    ) -> None:
        self.allowed_high_risk_tools = allowed_high_risk_tools
        self.write_guard = write_guard

    async def authorize(
        self,
        tool_name: str,
        level: PermissionLevel,
        args: dict[str, Any],
    ) -> PermissionDecision:
        if level == PermissionLevel.READ_ONLY:
            return PermissionDecision(allowed=True, reason="只读工具直通放行")

        if level == PermissionLevel.WORKSPACE_WRITE:
            if self.write_guard is not None:
                deny_reason = self.write_guard(tool_name, args)
                if deny_reason:
                    return PermissionDecision(allowed=False, reason=deny_reason)
            return PermissionDecision(allowed=True, reason="自动化模式工作区写入放行")

        if tool_name in self.allowed_high_risk_tools:
            return PermissionDecision(
                allowed=True,
                reason=f"自动化白名单放行高危工具 {tool_name}",
                requires_confirmation=True,
            )

        return PermissionDecision(
            allowed=False,
            reason=f"高危工具 {tool_name} 不在自动化放行白名单内，已拦截",
            requires_confirmation=True,
        )


class DenyHighRiskPolicy:
    """禁止全部高危操作的保守策略（只读与沙盒内写入正常放行）。"""

    def __init__(self, *, write_guard: WriteGuardFn | None = None) -> None:
        self.write_guard = write_guard

    async def authorize(
        self,
        tool_name: str,
        level: PermissionLevel,
        args: dict[str, Any],
    ) -> PermissionDecision:
        if level == PermissionLevel.READ_ONLY:
            return PermissionDecision(allowed=True, reason="只读工具直通放行")

        if level == PermissionLevel.WORKSPACE_WRITE:
            if self.write_guard is not None:
                deny_reason = self.write_guard(tool_name, args)
                if deny_reason:
                    return PermissionDecision(allowed=False, reason=deny_reason)
            return PermissionDecision(allowed=True, reason="工作区写入放行")

        return PermissionDecision(
            allowed=False,
            reason=f"当前策略禁止执行高危工具 {tool_name}",
            requires_confirmation=True,
        )

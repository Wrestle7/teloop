"""工具注册表与受控执行运行时（Pydantic 校验自愈 + 三级权限门控）。

所有工具调用统一从 ToolRegistry.execute() 进入，严格按 5 步流转：
1. 查找已注册工具；
2. 解析 JSON 并用 Pydantic v2 强类型校验（报错封装为 validation_error 回传模型自愈）；
3. 经过三级权限门控（拒绝封装为 permission_denied 回传模型）；
4. 执行具体工具函数（沙盒越界封装为 path_violation，其他异常兜底不崩 Loop）；
5. 可选写入 JSONL Trace 并返回统一 ToolResult。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from agent_harness.sandbox.process import ProcessCleanupError
from agent_harness.sandbox.workspace import PathViolationError, SandboxWorkspace
from agent_harness.schemas import ToolCall, ToolResult
from agent_harness.tools.permissions import PermissionLevel, PermissionPolicy
from agent_harness.trace import JsonlTraceWriter


DEFAULT_CORE_TOOLS: frozenset[str] = frozenset(
    {"list_files", "read_file", "grep", "edit_file", "run_pytest", "update_plan"}
)


def _tokenize_tool_text(text: str) -> set[str]:
    """轻量分词：用于工具数量过多时的按任务相关性筛选（零外部依赖）。"""
    tokens: set[str] = set()
    for raw in re.findall(r"[a-z0-9_]+", text.lower()):
        if len(raw) >= 2:
            tokens.add(raw)
        for part in raw.split("_"):
            if len(part) >= 2:
                tokens.add(part)
    for chunk in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(chunk) == 1:
            tokens.add(chunk)
        else:
            for i in range(len(chunk) - 1):
                tokens.add(chunk[i : i + 2])
    return tokens


def _clip_trace_preview(text: str, max_chars: int) -> str:
    """对落盘到 JSONL Trace 的超大工具输出做头尾预览截断，避免单份 Trace 膨胀至数 MB。"""
    if len(text) <= max_chars:
        return text
    marker = f"\n... [Trace 预览已截断，原长 {len(text)} 字符] ...\n"
    budget = max(0, max_chars - len(marker))
    head = int(budget * 0.4)
    tail = budget - head
    if len(marker) >= max_chars:
        return marker[:max_chars]
    return f"{text[:head]}{marker}{text[-tail:] if tail > 0 else ''}"


class ToolOutput(BaseModel):
    """单个工具函数内部返回的精简结果，由 Registry 补齐耗时与 tool_call_id。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool = True
    content: str
    error_type: str | None = None
    exit_code: int | None = None


ToolHandler = Callable[[Any], Awaitable[ToolOutput]]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """单个工具的元数据与强类型参数契约。"""

    name: str
    description: str
    args_model: type[BaseModel]
    permission_level: PermissionLevel
    handler: ToolHandler
    input_schema: dict[str, Any] | None = None
    always_include: bool = False
    mcp_server_id: str | None = None
    prepare: Callable[[BaseModel], None] | None = None

    def to_openai_tool(self) -> dict[str, Any]:
        """导出为 OpenAI Chat Completions 兼容的 Function Tool Schema。"""
        schema = (
            dict(self.input_schema)
            if self.input_schema is not None
            else self.args_model.model_json_schema()
        )
        schema.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }


def _format_validation_error(tool_name: str, exc: ValidationError) -> str:
    """将 Pydantic ValidationError 整理成模型易读、可直接自愈的纠错提示。"""
    lines = [f"工具 `{tool_name}` 参数校验失败，请修正以下字段后重试："]
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
        msg = err.get("msg", "invalid value")
        err_kind = err.get("type", "")
        lines.append(f"- 字段 `{loc}` ({err_kind}): {msg}")
    return "\n".join(lines)


class ToolRegistry:
    """管理全部工具定义并统一承接校验、权限门控与容错执行。"""

    def __init__(self, workspace: SandboxWorkspace | None = None) -> None:
        self.workspace = workspace
        self._specs: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec, *, replace: bool = False) -> None:
        """注册单个工具；默认禁止重名覆盖，显式传 replace=True 时可平滑替换为 MCP 等外部实现。"""
        if not replace and spec.name in self._specs:
            raise ValueError(f"工具名已存在，禁止重复注册: {spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def list_specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """导出全部已注册工具的 OpenAI Function Calling 描述列表。"""
        return [spec.to_openai_tool() for spec in self._specs.values()]

    def select_openai_tools(
        self,
        task: str,
        *,
        max_tools: int | None = None,
        core_tool_names: frozenset[str] = DEFAULT_CORE_TOOLS,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """当注册工具过多（如 30+ MCP/扩展工具）时，按“核心常驻 + 任务相关性 Top-K”裁剪工具菜单。"""
        all_specs = list(self._specs.values())
        all_openai = [spec.to_openai_tool() for spec in all_specs]
        chars_before = len(json.dumps(all_openai, ensure_ascii=False))

        if max_tools is None or len(all_specs) <= max_tools:
            return all_openai, {
                "total_tools": len(all_specs),
                "selected_tools": len(all_specs),
                "filtered_out": 0,
                "selected_names": [s.name for s in all_specs],
                "schema_chars_before": chars_before,
                "schema_chars_after": chars_before,
                "schema_chars_saved": 0,
            }

        core_specs: list[ToolSpec] = []
        ext_specs: list[ToolSpec] = []
        for spec in all_specs:
            if spec.always_include or spec.name in core_tool_names:
                core_specs.append(spec)
            else:
                ext_specs.append(spec)

        selected_specs = core_specs[:max_tools]
        remaining_slots = max(0, max_tools - len(selected_specs))
        if remaining_slots > 0 and ext_specs:
            query_tokens = _tokenize_tool_text(task)
            scored: list[tuple[float, int, ToolSpec]] = []
            for idx, spec in enumerate(ext_specs):
                name_tokens = _tokenize_tool_text(spec.name)
                desc_tokens = _tokenize_tool_text(spec.description) - name_tokens
                score = 2.0 * len(query_tokens & name_tokens) + 1.0 * len(query_tokens & desc_tokens)
                scored.append((score, -idx, spec))
            scored.sort(reverse=True)
            selected_specs.extend(spec for _, _, spec in scored[:remaining_slots])

        selected_openai = [spec.to_openai_tool() for spec in selected_specs]
        chars_after = len(json.dumps(selected_openai, ensure_ascii=False))
        return selected_openai, {
            "total_tools": len(all_specs),
            "selected_tools": len(selected_specs),
            "filtered_out": len(all_specs) - len(selected_specs),
            "selected_names": [s.name for s in selected_specs],
            "schema_chars_before": chars_before,
            "schema_chars_after": chars_after,
            "schema_chars_saved": max(0, chars_before - chars_after),
        }

    async def execute(
        self,
        call: ToolCall,
        *,
        permission_policy: PermissionPolicy,
        trace: JsonlTraceWriter | None = None,
        step: int = 0,
        timeout_sec: float | None = None,
        max_trace_content_chars: int = 4_000,
        before_execute: Callable[[], None] | None = None,
    ) -> ToolResult:
        """执行一次模型发起的工具调用；任何业务/校验/权限/超时错误均返回结构化 ToolResult。"""
        started = time.perf_counter()

        def _finish(
            *,
            ok: bool,
            content: str,
            error_type: str | None = None,
            exit_code: int | None = None,
        ) -> ToolResult:
            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                ok=ok,
                content=content,
                error_type=error_type,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
                exit_code=exit_code,
            )
            if trace is not None:
                payload = result.model_dump()
                if len(result.content) > max_trace_content_chars:
                    payload["content"] = _clip_trace_preview(
                        result.content,
                        max_trace_content_chars,
                    )
                    payload["original_chars"] = len(result.content)
                    payload["trace_truncated"] = True
                trace.write_event(
                    step=step,
                    event_type="tool_result",
                    payload=payload,
                )
            return result

        # 1. 查找已注册工具
        spec = self._specs.get(call.name)
        if spec is None:
            available = ", ".join(sorted(self._specs.keys()))
            return _finish(
                ok=False,
                error_type="unknown_tool",
                content=f"未知工具 `{call.name}`。当前可用工具: [{available}]。",
            )

        # 2. 解析原始 JSON 参数
        try:
            raw_args = json.loads(call.arguments_raw)
        except json.JSONDecodeError as exc:
            return _finish(
                ok=False,
                error_type="validation_error",
                content=(
                    f"工具 `{call.name}` 参数不是合法 JSON（{exc.msg}，位置 {exc.pos}）。"
                    "请输出合法 JSON 对象并重试。"
                ),
            )

        if not isinstance(raw_args, dict):
            return _finish(
                ok=False,
                error_type="validation_error",
                content=f"工具 `{call.name}` 参数必须是 JSON 对象（dict），当前类型为 {type(raw_args).__name__}。",
            )

        # 3. Pydantic v2 强类型参数校验（失败直接回传给模型自愈）
        try:
            validated_args = spec.args_model.model_validate(raw_args)
        except ValidationError as exc:
            return _finish(
                ok=False,
                error_type="validation_error",
                content=_format_validation_error(call.name, exc),
            )

        # 4. 三级权限门控
        decision = await permission_policy.authorize(
            spec.name,
            spec.permission_level,
            validated_args.model_dump(),
        )
        if trace is not None:
            trace.write_event(
                step=step,
                event_type="permission_check",
                payload={
                    "tool_call_id": call.id,
                    "name": spec.name,
                    "level": spec.permission_level.value,
                    "allowed": decision.allowed,
                    "reason": decision.reason,
                    "requires_confirmation": decision.requires_confirmation,
                },
            )
        if not decision.allowed:
            return _finish(
                ok=False,
                error_type="permission_denied",
                content=f"权限门控拦截（{spec.permission_level.value}）：{decision.reason}",
            )

        if spec.prepare is not None:
            try:
                spec.prepare(validated_args)
            except PathViolationError as exc:
                return _finish(ok=False, error_type="path_violation", content=str(exc))
        # 审批中断可重新申请。已许可的动作在真正派发前持久化，写入失败直接终止。
        if before_execute is not None:
            before_execute()
        if trace is not None and spec.mcp_server_id:
            trace.write_event(step, "mcp_called", {
                "server": spec.mcp_server_id, "name": spec.name, "tool_call_id": call.id,
            })
        # 5. 执行具体工具（带可选统一超时兜底）并捕获沙盒越界与其他运行时异常
        try:
            if timeout_sec is not None:
                output = await asyncio.wait_for(
                    spec.handler(validated_args),
                    timeout=timeout_sec,
                )
            else:
                output = await spec.handler(validated_args)
        except asyncio.TimeoutError:
            return _finish(
                ok=False,
                error_type="timeout",
                content=(
                    f"工具 `{call.name}` 执行超时（>{timeout_sec}s），已由 ToolRegistry 兜底中止。"
                    "请缩小查询范围、排查死循环或改用其他工具。"
                ),
            )
        except PathViolationError as exc:
            return _finish(
                ok=False,
                error_type="path_violation",
                content=str(exc),
            )
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            return _finish(
                ok=False,
                error_type="tool_error",
                content=str(exc),
            )
        except ProcessCleanupError:
            raise
        except Exception as exc:  # noqa: BLE001 - 工具执行不得击穿 Agent Loop
            return _finish(
                ok=False,
                error_type="internal_error",
                content=f"工具 `{call.name}` 执行发生未预期异常: {type(exc).__name__}: {exc}",
            )

        return _finish(
            ok=output.ok,
            content=output.content,
            error_type=output.error_type,
            exit_code=output.exit_code,
        )

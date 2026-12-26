"""基于官方 MCP Python SDK 的 stdio MCP Client 与 ToolRegistry 适配器。

职责：
1. 以独立子进程方式拉起 MCP Server，使用 AsyncExitStack 严格托管进程生命周期；
2. 通过标准 `initialize` -> `list_tools` 自动发现外部工具；
3. 将发现的每个 MCP 工具动态包装为标准 ToolSpec 注册进现有 ToolRegistry，
   使 AgentLoop、三级权限门控、Pydantic 参数自愈与 JSONL Trace 全部零侵入兼容。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from anyio import BrokenResourceError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import BaseModel, ConfigDict, create_model

from agent_harness.tools.permissions import PermissionLevel
from agent_harness.tools.registry import ToolOutput, ToolRegistry, ToolSpec


_ERROR_TAG_PATTERN = re.compile(
    r"\[(path_violation|validation_error|tool_error|permission_denied|edit_error)\]\s*(.*)",
    re.DOTALL,
)


def _json_schema_type_to_python(prop_schema: dict[str, Any]) -> Any:
    """将常见 JSON Schema 字段类型映射为 Python 类型注解，供动态 Pydantic 校验使用。"""
    type_map: dict[str, Any] = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[Any],
        "object": dict[str, Any],
        "null": type(None),
    }

    if "type" in prop_schema:
        raw_t = prop_schema["type"]
        if isinstance(raw_t, str):
            return type_map.get(raw_t, Any)
        if isinstance(raw_t, list):
            py_types = tuple(type_map.get(t, Any) for t in raw_t if isinstance(t, str))
            return Any if not py_types else _union_types(py_types)

    if "anyOf" in prop_schema and isinstance(prop_schema["anyOf"], list):
        sub_types = tuple(
            _json_schema_type_to_python(sub)
            for sub in prop_schema["anyOf"]
            if isinstance(sub, dict)
        )
        return Any if not sub_types else _union_types(sub_types)

    return Any


def _union_types(types: tuple[Any, ...]) -> Any:
    result = types[0]
    for item in types[1:]:
        result = result | item
    return result


def _build_args_model_from_json_schema(tool_name: str, input_schema: dict[str, Any]) -> type[BaseModel]:
    """根据 MCP 工具返回的 JSON Schema 动态构造严格 Pydantic v2 参数模型（extra='forbid'）。"""
    properties = input_schema.get("properties") or {}
    required = set(input_schema.get("required") or [])
    fields: dict[str, Any] = {}

    for field_name, prop_schema in properties.items():
        if not isinstance(prop_schema, dict):
            fields[field_name] = (Any, ...)
            continue
        py_type = _json_schema_type_to_python(prop_schema)
        if field_name in required and "default" not in prop_schema:
            fields[field_name] = (py_type, ...)
        else:
            default_val = prop_schema.get("default", None)
            fields[field_name] = (py_type, default_val)

    safe_cls_name = f"MCP_{re.sub(r'[^0-9a-zA-Z_]', '_', tool_name)}_Args"
    return create_model(
        safe_cls_name,
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )


def _extract_mcp_text(content_blocks: list[Any]) -> str:
    """提取 MCP CallToolResult.content 中的全部文本块。"""
    parts: list[str] = []
    for block in content_blocks or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
        else:
            parts.append(str(block))
    return "\n".join(parts)


class StdioMCPClient:
    """管理单个 stdio MCP Server 连接并将其工具桥接进 ToolRegistry。"""

    def __init__(
        self,
        server_params: StdioServerParameters,
        *,
        call_timeout_sec: float = 30.0,
    ) -> None:
        self.server_params = server_params
        self.call_timeout_sec = call_timeout_sec
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    @classmethod
    def for_readonly_sandbox(
        cls,
        sandbox_root: str | Path,
        *,
        call_timeout_sec: float = 30.0,
    ) -> StdioMCPClient:
        """构造连接本地只读沙盒 MCP Server（read_file / grep）的客户端。"""
        src_dir = Path(__file__).resolve().parents[2]
        env = os.environ.copy()
        existing_py_path = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{src_dir}{os.pathsep}{existing_py_path}" if existing_py_path else str(src_dir)
        )
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "agent_harness.tools.mcp_server",
                "--sandbox-root",
                str(Path(sandbox_root).resolve()),
            ],
            env=env,
        )
        return cls(params, call_timeout_sec=call_timeout_sec)

    async def __aenter__(self) -> StdioMCPClient:
        # 外层直到本方法返回才能登记退出回调。握手被取消时，由当前任务清理已打开的传输和会话。
        async with AsyncExitStack() as stack:
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(self.server_params)
            )
            session = await stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            try:
                await asyncio.wait_for(session.initialize(), timeout=self.call_timeout_sec)
            except asyncio.CancelledError as stop:
                # 迟到的握手响应可能发往刚关闭的 SDK 接收流。保留原停止原因和关闭诊断。
                try:
                    await stack.aclose()
                except (BrokenResourceError, BaseExceptionGroup) as closed:
                    if isinstance(closed, BaseExceptionGroup) and closed.split(BrokenResourceError)[1] is not None:
                        raise
                    stop.add_note(f"MCP 握手已中断，关闭期间收到迟到响应：{closed!r}")
                raise
            self._stack = stack.pop_all()
            self._session = session
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            await stack.aclose()

    def _require_session(self) -> ClientSession:
        if self._session is None:
            raise RuntimeError("StdioMCPClient 尚未连接，请使用 `async with` 上下文。")
        return self._session

    async def list_tools(self) -> list[Any]:
        """向 MCP Server 发起 tools/list 自动发现全部可用工具。"""
        session = self._require_session()
        response = await asyncio.wait_for(session.list_tools(), timeout=self.call_timeout_sec)
        return list(response.tools)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolOutput:
        """通过 MCP 协议调用远端工具，带超时保护与结构化错误映射。"""
        session = self._require_session()
        try:
            call_result = await asyncio.wait_for(
                session.call_tool(name, arguments=arguments),
                timeout=self.call_timeout_sec,
            )
        except asyncio.TimeoutError:
            return ToolOutput(
                ok=False,
                error_type="timeout",
                content=f"MCP 工具 `{name}` 调用超时（>{self.call_timeout_sec}s）。",
            )
        except Exception as exc:  # noqa: BLE001
            return ToolOutput(
                ok=False,
                error_type="mcp_error",
                content=f"MCP 工具 `{name}` 通信异常: {type(exc).__name__}: {exc}",
            )

        text = _extract_mcp_text(call_result.content)
        if getattr(call_result, "isError", False):
            match = _ERROR_TAG_PATTERN.search(text)
            if match:
                return ToolOutput(ok=False, error_type=match.group(1), content=match.group(2).strip())
            return ToolOutput(ok=False, error_type="mcp_error", content=text or f"MCP 工具 `{name}` 执行失败。")

        return ToolOutput(ok=True, content=text)

    async def register_into(
        self,
        registry: ToolRegistry,
        *,
        permission_levels: dict[str, PermissionLevel] | None = None,
        default_level: PermissionLevel = PermissionLevel.READ_ONLY,
        replace: bool = True,
    ) -> list[str]:
        """自动发现 MCP 工具并将其适配为 ToolSpec 注册进现有 ToolRegistry。"""
        discovered = await self.list_tools()
        levels = permission_levels or {}
        registered_names: list[str] = []

        for tool in discovered:
            tool_name: str = tool.name
            description: str = tool.description or f"MCP tool: {tool_name}"
            input_schema: dict[str, Any] = dict(tool.inputSchema or {"type": "object", "properties": {}})
            args_model = _build_args_model_from_json_schema(tool_name, input_schema)
            perm = levels.get(tool_name, default_level)

            def _make_handler(bound_name: str) -> Any:
                async def _handler(validated_args: BaseModel) -> ToolOutput:
                    # 省略值为 None 的可选字段，兼容服务端默认参数
                    raw_payload = validated_args.model_dump(exclude_none=True)
                    return await self.call_tool(bound_name, raw_payload)

                return _handler

            registry.register(
                ToolSpec(
                    name=tool_name,
                    description=description,
                    args_model=args_model,
                    permission_level=perm,
                    handler=_make_handler(tool_name),
                    input_schema=input_schema,
                ),
                replace=replace,
            )
            registered_names.append(tool_name)

        return registered_names

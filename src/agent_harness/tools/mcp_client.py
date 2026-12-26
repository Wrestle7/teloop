"""基于官方 MCP Python SDK 的 stdio MCP Client 与 ToolRegistry 适配器。

职责：
1. 以独立子进程方式拉起 MCP Server，使用 AsyncExitStack 严格托管进程生命周期；
2. 通过标准 `initialize` -> `list_tools` 自动发现外部工具；
3. 内置桥只接管受控读取。外部服务按独立登记和参数模式逐项授权。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from anyio import BrokenResourceError
from jsonschema.validators import validator_for
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import BaseModel, RootModel, model_validator
from referencing import Registry
from referencing.exceptions import Unresolvable

from agent_harness.sandbox.patch import checked_path, private_component
from agent_harness.sandbox.workspace import PathViolationError, SandboxWorkspace
from agent_harness.tools.permissions import PermissionLevel
from agent_harness.tools.registry import ToolOutput, ToolRegistry, ToolSpec

if TYPE_CHECKING:
    from agent_harness.tools.mcp_catalog import MCPServer


@asynccontextmanager
async def mcp_directory(prefix: str, parent: Path | None = None):
    """Windows 进程终止后，工作目录句柄可能短暂占用。只重试此目录的释放。"""
    folder = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
    try:
        yield Path(folder.name)
    finally:
        for attempt in range(7):
            try:
                folder.cleanup()
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in {5, 32, 145} or attempt == 6:
                    raise
                await asyncio.sleep(0.02 * 2**attempt)


def private_mcp_name(name: str) -> bool:
    """额外排除常见凭据源和独立评测材料。完整的内容分类仍由仓库管理员负责。"""
    key = name.casefold().rstrip(" .")
    return (private_component(key, root=False)
            or key in {".npmrc", ".pypirc", ".netrc", ".ssh", ".aws", ".gnupg", ".git-credentials",
                       "credentials", "credentials.json", "id_rsa", "id_ed25519", "secrets", "secrets.json"}
            or key.startswith(("test_hidden", "hidden_test", "reference_patch", "reference_solution"))
            or key.endswith((".pem", ".key", ".p12", ".pfx", ".jks")))


def child_environment(home: Path) -> dict[str, str]:
    """覆盖 SDK 的默认主目录继承。外部桥使用自身的临时目录和预登记的绝对命令。"""
    folder = str(home)
    result = {k: folder for k in ("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")}
    result.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
                  PYTHONNOUSERSITE="1", PYTHONSAFEPATH="1", LOGNAME="", USER="", USERNAME="", SHELL="",
                  TERM="dumb", HOMEDRIVE=home.drive, HOMEPATH=folder[len(home.drive):],
                  PATH=str(Path(os.environ["SYSTEMROOT"]) / "System32") if os.name == "nt" else os.defpath)
    return result


_ERROR_TAG_PATTERN = re.compile(
    r"\[(path_violation|validation_error|tool_error|permission_denied|edit_error)\]\s*(.*)",
    re.DOTALL,
)


def _build_args_model_from_json_schema(tool_name: str, input_schema: dict[str, Any]) -> type[BaseModel]:
    """保留完整约束，不做类型强转，不允许校验器自行从网络加载外部引用。"""
    schema = dict(input_schema)
    if schema.get("type") != "object":
        raise ValueError("MCP 工具参数须为对象")
    schema.setdefault("additionalProperties", False)
    cls = validator_for(schema, default=None) if "$schema" in schema else validator_for(schema)
    if cls is None:
        raise ValueError("MCP 使用了不支持的参数模式")
    cls.check_schema(schema)
    validator = cls(schema, registry=Registry())

    class Arguments(RootModel[dict[str, Any]]):
        @model_validator(mode="before")
        @classmethod
        def _validate(cls, value):
            try:
                error = next(validator.iter_errors(value), None)
            except Unresolvable:
                raise ValueError("MCP 参数模式引用未在本地定义") from None
            if error:
                raise ValueError(f"{tool_name} 参数不符合 {error.validator} 约束")
            return value

    return Arguments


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
        server: MCPServer | None = None,
        mirror: SandboxWorkspace | None = None,
    ) -> None:
        self.server_params = server_params
        self.call_timeout_sec = call_timeout_sec
        self._builtin = False
        self._server = server
        self._mirror = mirror
        self._synced: dict[str, bytes] = {}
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
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "agent_harness.tools.mcp_server",
                "--sandbox-root",
                str(Path(sandbox_root).resolve()),
            ],
            env={"PYTHONPATH": str(src_dir)},
        )
        client = cls(params, call_timeout_sec=call_timeout_sec)
        client._builtin = True
        return client

    async def __aenter__(self) -> StdioMCPClient:
        # 外层直到本方法返回才能登记退出回调。握手被取消时，由当前任务清理已打开的传输和会话。
        async with AsyncExitStack() as stack:
            if self._builtin:
                home = await stack.enter_async_context(mcp_directory("mcp-home-"))
                self.server_params.cwd = home
                self.server_params.env = {**child_environment(home), "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
            # 第三方进程的 stderr 可能包含私有目录和启动参数，不转发到服务日志。
            errlog = stack.enter_context(open(os.devnull, "w", encoding="utf8"))
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(self.server_params, errlog=errlog)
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
        tools, cursors = [], set()
        cursor = None
        async with asyncio.timeout(self.call_timeout_sec):
            while True:
                response = await session.list_tools(cursor=cursor)
                tools.extend(response.tools)
                cursor = response.nextCursor
                if len(tools) > 256 or cursor in cursors or len(cursors) >= 32:
                    raise ValueError("MCP 工具列表过长或重复分页")
                if not cursor:
                    break
                cursors.add(cursor)
        if len({tool.name for tool in tools}) != len(tools):
            raise ValueError("MCP 服务返回了重复工具名")
        return tools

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
            if self._server:
                return ToolOutput(ok=False, error_type="mcp_error",
                                  content=f"外部 MCP 通信失败（{type(exc).__name__}）。")
            return ToolOutput(
                ok=False,
                error_type="mcp_error",
                content=f"MCP 工具 `{name}` 通信异常: {type(exc).__name__}: {exc}",
            )

        text = _extract_mcp_text(call_result.content)
        if self._server:
            if getattr(call_result, "isError", False):
                return ToolOutput(ok=False, error_type="mcp_error", content="外部 MCP 工具未能完成此次读取。")
            if self._mirror is not None:
                text = text.replace(str(self._mirror.root), ".").replace(self._mirror.root.as_posix(), ".")
        if getattr(call_result, "isError", False):
            match = _ERROR_TAG_PATTERN.search(text)
            if match:
                return ToolOutput(ok=False, error_type=match.group(1), content=match.group(2).strip())
            return ToolOutput(ok=False, error_type="mcp_error", content=text or f"MCP 工具 `{name}` 执行失败。")

        return ToolOutput(ok=True, content=text)

    def _prepare(self, registry: ToolRegistry, args: BaseModel) -> None:
        """外部进程只接触公开副本。同步已登记的主进程编辑，不允许请求提供绝对路径。"""
        box, mirror = registry.workspace, self._mirror
        if box is None or mirror is None:
            raise PathViolationError("MCP 未绑定隔离副本")

        def check(value: Any) -> None:
            if isinstance(value, dict):
                for item in value.values():
                    check(item)
            elif isinstance(value, list):
                for item in value:
                    check(item)
            elif isinstance(value, str):
                name = value.strip().replace("\\", "/")
                if (name.startswith(("/", "~")) or ":" in name or "\x00" in name
                        or any(part == ".." or private_mcp_name(part) or private_component(part, root=index == 0)
                               for index, part in enumerate(Path(name).parts))):
                    raise PathViolationError("外部 MCP 仅可读取公开工作副本")
        check(args.model_dump())
        for rel, (before, after) in box.changes.items():
            if self._synced.get(rel) == after or any(private_mcp_name(part) for part in Path(rel).parts):
                continue
            target = checked_path(mirror.root, rel)
            if (target.read_bytes() if target.exists() else None) != self._synced.get(rel, before):
                raise PathViolationError("外部 MCP 副本出现未登记变化")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(after)
            self._synced[rel] = after

    async def register_into(
        self,
        registry: ToolRegistry,
        *,
        permission_levels: dict[str, PermissionLevel] | None = None,
        replace: bool = False,
    ) -> list[str]:
        """只有项目内置桥允许替换原有同名只读处理器。未登记的连接仅可探测。"""
        server = self._server
        if not self._builtin and (server is None or self._mirror is None or replace or permission_levels):
            raise ValueError("外部 MCP 必须经过管理员登记且不能覆盖现有工具")
        if permission_levels and any(level != PermissionLevel.READ_ONLY for level in permission_levels.values()):
            raise ValueError("只读 MCP 桥不支持扩大权限")
        discovered = await self.list_tools()
        allowed = set(dict(server.permissions)) if server else {"read_file", "grep"}
        if allowed - {item.name for item in discovered}:
            raise ValueError("MCP 未返回全部获准工具")
        pending = []

        for tool in discovered:
            tool_name: str = tool.name
            if tool_name not in allowed:
                continue
            if server and tool.annotations and (
                tool.annotations.readOnlyHint is False or tool.annotations.destructiveHint is True
            ):
                raise ValueError("MCP 声明的工具行为与只读授权冲突")
            name = server.alias(tool_name) if server else tool_name
            existing = registry.get(name)
            if existing and (not replace or existing.permission_level != PermissionLevel.READ_ONLY):
                raise ValueError("MCP 工具与已有工具冲突")
            description: str = tool.description or f"MCP tool: {tool_name}"
            input_schema = dict(tool.inputSchema)
            args_model = _build_args_model_from_json_schema(name, input_schema)

            def _make_handler(bound_name: str) -> Any:
                async def _handler(validated_args: BaseModel) -> ToolOutput:
                    # 省略值为 None 的可选字段，兼容服务端默认参数
                    raw_payload = validated_args.model_dump(exclude_none=True)
                    return await self.call_tool(bound_name, raw_payload)

                return _handler

            pending.append(
                ToolSpec(
                    name=name,
                    description=description,
                    args_model=args_model,
                    permission_level=PermissionLevel.READ_ONLY,
                    handler=_make_handler(tool_name),
                    input_schema=input_schema,
                    mcp_server_id=server.id if server else "builtin",
                    prepare=(lambda args: self._prepare(registry, args)) if server else None,
                )
            )
        for spec in pending:
            registry.register(spec, replace=replace)
        return [spec.name for spec in pending]

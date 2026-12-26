"""管理员登记、任务选择与启动探测。命令只来自受信任的本地配置。"""
from __future__ import annotations

from contextlib import AsyncExitStack
from hashlib import file_digest
import json
from pathlib import Path
import re
from typing import Literal

from mcp import StdioServerParameters
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator, model_validator

from agent_harness.sandbox.patch import manifest_digest
from agent_harness.sandbox.workspace import DEFAULT_IGNORE_NAMES, SandboxWorkspace
from agent_harness.tools.mcp_client import StdioMCPClient, child_environment, mcp_directory, private_mcp_name
from agent_harness.tools.registry import ToolRegistry


_PROTECTED = frozenset({
    "edit_file", "create_file", "write_file", "delete_file", "remove_file", "move_file",
    "create_directory", "run_command", "run_pytest", "verify", "verify_public", "update_plan",
    "submit", "apply_patch", "export_patch", "run_hidden_tests", "run_hidden_tests_holdout",
})
_SECRET_ARG = re.compile(r"(?i)^(?:--?)?(?:api[-_]?key|bearer|secret|token|password|authorization)(?:=|$)|^sk[-_]")


def _paths(command: str, args: tuple[str, ...]):
    """识别显式登记的路径，包括 --option=PATH。动态替换只支持独立的 {workspace}。"""
    for arg in (command, *args):
        path = Path(arg.partition("=")[2] if arg.startswith("-") and "=" in arg else arg)
        if (private_mcp_name(path.name) or ".." in path.parts
                or any(private_mcp_name(part) for part in path.parts[:-1] if part.casefold() != ".tmp_sandbox")):
            raise ValueError("MCP 不能通过启动参数访问私有目录或凭据文件")
        if path.is_absolute():
            yield path


def _launcher(command: str, args: tuple[str, ...]) -> str:
    """登记时固定命令和显式入口脚本。并非下游依赖及操作系统环境的可复现构建证明。"""
    files = {}
    for path in _paths(command, args):
        if path.is_file():
            with path.open("rb") as handle:
                files[str(path)] = file_digest(handle, "sha256").hexdigest()
    return manifest_digest(files)


class MCPServer(BaseModel):
    """外部扩展仅开放管理员逐项声明的只读能力。"""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,23}$")
    command: str = Field(min_length=1, max_length=1024, repr=False)
    args: tuple[str, ...] = Field(default=(), max_length=32, repr=False)
    permissions: tuple[tuple[str, Literal["read_only"]], ...] = Field(default=(), max_length=32)
    launcher_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", repr=False)

    @field_validator("permissions", mode="before")
    @classmethod
    def _grants(cls, value):
        if not isinstance(value, dict):
            raise ValueError("MCP 权限须逐项登记")
        return tuple(sorted(value.items()))

    @field_serializer("permissions")
    def _output(self, value):
        return dict(value)

    @model_validator(mode="after")
    def _validate(self):
        if self.id == "builtin" or self.id.startswith(("sk-", "token-", "bearer-")):
            raise ValueError("MCP 服务名保留")
        command = Path(self.command)
        if (not command.is_absolute() or not self.command.isprintable()
                or command.suffix.lower() in {".bat", ".cmd", ".ps1", ".sh"}
                or command.stem.lower() in {"cmd", "pwsh", "powershell", "sh", "bash", "env"}):
            raise ValueError("MCP 需要明确的可执行文件绝对路径，不能使用命令解释器")
        for arg in self.args:
            if (not arg.isprintable() or len(arg) > 1024 or _SECRET_ARG.search(arg)
                    or arg.startswith(("-c", "-e", "--eval", "--command", "--print", "-p", "@"))
                    or (arg != "{workspace}" and ("{" in arg or "}" in arg))):
                raise ValueError("MCP 启动参数不允许凭据、内联代码或动态表达式")
        for name, _ in self.permissions:
            if (not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) or len(self.alias(name)) > 64
                    or name.lower() in _PROTECTED or name.lower().startswith(("sk-", "token-", "bearer-"))):
                raise ValueError("外部 MCP 工具名称无效或属于受保护的操作")
        if self.launcher_digest is None:
            object.__setattr__(self, "launcher_digest", _launcher(self.command, self.args))
        return self

    def alias(self, name: str) -> str:
        return f"mcp__{self.id}__{name}"


def _unique_pairs(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("MCP 文件存在重复字段")
        data[key] = value
    return data


def load_mcp_config(path: Path | None) -> tuple[MCPServer, ...]:
    if path is None:
        return ()
    try:
        if path.stat().st_size > 262144:
            raise ValueError
        config = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_pairs)
        if (not isinstance(config, dict) or set(config) != {"servers"}
                or not isinstance(config["servers"], list) or len(config["servers"]) > 16):
            raise ValueError
        servers = tuple(MCPServer.model_validate(item) for item in config["servers"])
        if len({server.id for server in servers}) != len(servers):
            raise ValueError
    except (OSError, TypeError, ValueError, RecursionError):
        raise ValueError("无法读取 MCP 登记清单，请核对文件、服务 ID、命令和逐项权限") from None
    return servers


def resolve_mcp_servers(servers: tuple[MCPServer, ...], ids: list[str] | tuple[str, ...] | None) -> tuple[MCPServer, ...]:
    wanted = ids or ()
    catalog = {s.id: s for s in servers}
    if (len(catalog) != len(servers) or len(set(wanted)) != len(wanted)
            or any(name not in catalog for name in wanted)):
        raise ValueError("MCP 服务未登记或重复选择")
    if any(not catalog[name].permissions for name in wanted):
        raise ValueError("所选 MCP 服务没有获得工具授权")
    return tuple(catalog[name] for name in sorted(wanted))


def _manifest(server: MCPServer, registry: ToolRegistry, names: list[str]) -> str:
    return manifest_digest({"server": server.model_dump(mode="json"),
                            "tools": [registry.get(name).to_openai_tool() for name in sorted(names)]})


def _summary(server: MCPServer | None) -> dict:
    return dict(id=server.id if server else "builtin", builtin=server is None, registered=True,
                probed=False, available=None, reason="not_probed",
                tools=[server.alias(name) for name, _ in server.permissions] if server else ["grep", "read_file"])


async def attach_server(stack: AsyncExitStack, server: MCPServer | None, box: SandboxWorkspace,
                        registry: ToolRegistry, timeout_sec: float, *, probe: bool = False) -> dict:
    """探测和正式装配走同一注册入口，探测使用空副本，绝不借用用户仓库。"""
    if server is None:
        client = StdioMCPClient.for_readonly_sandbox(box.root, call_timeout_sec=timeout_sec)
    else:
        if not server.permissions:
            raise ValueError("MCP 没有可用授权")
        if not probe:
            source = box.source_repo.resolve(strict=True)
            for path in _paths(server.command, server.args):
                resolved = path.resolve()
                if resolved.is_relative_to(source) or source.is_relative_to(resolved):
                    raise ValueError("MCP 不能引用原始仓库，请用 {workspace} 传递公开副本")
        if _launcher(server.command, server.args) != server.launcher_digest:
            raise ValueError("MCP 入口与登记时不同，拒绝执行")
        parent = await stack.enter_async_context(mcp_directory("teloop-mcp-", box.work_parent))
        private = frozenset(p.name for p in box.root.rglob("*") if private_mcp_name(p.name))
        isolated = stack.enter_context(SandboxWorkspace(
            box.root, work_parent=parent, ignore_names=DEFAULT_IGNORE_NAMES | private,
        ))
        home = parent / "home"
        home.mkdir()
        params = StdioServerParameters(
            command=server.command,
            args=[str(isolated.root) if arg == "{workspace}" else arg for arg in server.args],
            cwd=isolated.root, env=child_environment(home),
        )
        client = StdioMCPClient(params, call_timeout_sec=timeout_sec, server=server, mirror=isolated)
    await stack.enter_async_context(client)
    names = await client.register_into(registry, replace=server is None)
    summary = _summary(server)
    summary.update(probed=True, available=bool(names), reason="" if names else "no_authorized_tools",
                   tools=sorted(names), loaded=sorted(names), called=[])
    if server:
        summary["manifest_digest"] = _manifest(server, registry, names)
    return summary


async def mcp_capabilities(servers: tuple[MCPServer, ...] = (), *, probe: bool = False,
                           work_parent: Path | None = None, timeout_sec: float = 10) -> list[dict]:
    results = []
    for server in (None, *servers):
        item = _summary(server)
        if not item["tools"]:
            item.update(available=False, reason="no_authorized_tools")
        elif probe:
            try:
                async with AsyncExitStack() as stack:
                    path = await stack.enter_async_context(mcp_directory("mcp-probe-", work_parent))
                    box = SandboxWorkspace.from_existing_dir(path, work_parent=work_parent)
                    report = await attach_server(stack, server, box, ToolRegistry(box), timeout_sec, probe=True)
                    item.update({key: report[key] for key in item})
            except Exception as exc:
                reason = ("command_missing" if isinstance(exc, FileNotFoundError) else
                          "probe_timeout" if isinstance(exc, TimeoutError) else
                          "policy_mismatch" if isinstance(exc, ValueError) else "probe_failed")
                item.update(probed=True, available=False, reason=reason)
        results.append(item)
    return results

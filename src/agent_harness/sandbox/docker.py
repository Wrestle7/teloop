"""Docker 容器隔离沙盒执行后端（短命容器 + 断网 + 资源配额 + 强制回收）。

安全与资源隔离特性：
1. `--network none`：彻底断网，杜绝恶意/误操作外联请求；
2. `--cpus 1 --memory 512m --pids-limit 64`：硬限制 CPU、内存与进程数（防 Fork 炸弹与 OOM）；
3. `--read-only` + `--tmpfs /tmp:rw,nosuid,size=64m`：只读根文件系统，仅挂载 `/workspace` 与临时内存盘；
4. 确定性 `--name agent-sb-<uuid>`：超时或收到 `asyncio.CancelledError`（SSE 客户端断连）时，
   立即执行 `docker rm -f <容器名>`，把容器及内部全部子孙进程一并强杀清理，零僵尸容器残留。
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from agent_harness.sandbox.process import (
    DEFAULT_MAX_STREAM_BYTES,
    CommandResult,
    _read_stream_capped,
    kill_process_tree,
)

DEFAULT_DOCKER_IMAGE = "agent-harness-sandbox:py311"


class DockerSandboxLimits(BaseModel):
    """Docker 沙盒容器的资源与安全配额。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cpus: str = Field(default="1", min_length=1)
    memory: str = Field(default="512m", min_length=1)
    pids_limit: int = Field(default=64, ge=8, le=1024)
    network: str = Field(default="none", min_length=1)
    tmpfs_size: str = Field(default="64m", min_length=1)


class DockerAvailability(BaseModel):
    """宿主机 Docker 守护进程与沙盒镜像就绪状态。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cli_installed: bool
    daemon_running: bool
    image_ready: bool
    image: str
    detail: str

    @property
    def ready(self) -> bool:
        return self.cli_installed and self.daemon_running and self.image_ready


def check_docker_available(
    image: str = DEFAULT_DOCKER_IMAGE,
    *,
    timeout_sec: float = 4.0,
) -> DockerAvailability:
    """快速预检宿主机 Docker 守护进程与指定沙盒镜像是否就绪（Fail-Fast）。"""
    if shutil.which("docker") is None:
        return DockerAvailability(
            cli_installed=False,
            daemon_running=False,
            image_ready=False,
            image=image,
            detail="未检测到 docker CLI，请先安装并启动 Docker Desktop。",
        )

    try:
        info = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return DockerAvailability(
            cli_installed=True,
            daemon_running=False,
            image_ready=False,
            image=image,
            detail=f"连接 Docker 守护进程超时或失败：{exc}",
        )

    if info.returncode != 0:
        err_hint = (info.stderr or info.stdout or "").strip().splitlines()
        msg = err_hint[0] if err_hint else "Docker 守护进程未运行"
        return DockerAvailability(
            cli_installed=True,
            daemon_running=False,
            image_ready=False,
            image=image,
            detail=f"Docker 守护进程未启动，请先打开 Docker Desktop（{msg}）。",
        )

    server_ver = info.stdout.strip() or "unknown"
    try:
        inspect = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return DockerAvailability(
            cli_installed=True,
            daemon_running=True,
            image_ready=False,
            image=image,
            detail=f"检查镜像 `{image}` 失败：{exc}",
        )

    if inspect.returncode != 0:
        return DockerAvailability(
            cli_installed=True,
            daemon_running=True,
            image_ready=False,
            image=image,
            detail=(
                f"Docker 已运行（v{server_ver}），但沙盒镜像 `{image}` 尚未构建。"
                f"请执行：docker build -f Dockerfile.sandbox -t {image} ."
            ),
        )

    return DockerAvailability(
        cli_installed=True,
        daemon_running=True,
        image_ready=True,
        image=image,
        detail=f"Docker 就绪（v{server_ver}，镜像 {image}）",
    )


def force_remove_container(container_name: str, *, timeout_sec: float = 5.0) -> bool:
    """强制杀死并移除指定 Docker 容器，确保超时或断连后零僵尸容器残留。"""
    if not container_name:
        return False
    try:
        res = subprocess.run(
            ["docker", "rm", "-f", container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_sec,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def build_docker_run_command(
    inner_cmd: list[str],
    *,
    cwd: Path,
    image: str = DEFAULT_DOCKER_IMAGE,
    limits: DockerSandboxLimits | None = None,
    container_name: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    """构造带断网、资源配额与只读根文件系统的 `docker run` 命令及唯一容器名。"""
    eff_limits = limits or DockerSandboxLimits()
    cname = container_name or f"agent-sb-{uuid4().hex[:12]}"
    host_mount = str(cwd.resolve())

    cmd: list[str] = [
        "docker",
        "run",
        "--rm",
        "--name",
        cname,
        "--network",
        eff_limits.network,
        "--cpus",
        eff_limits.cpus,
        "--memory",
        eff_limits.memory,
        "--pids-limit",
        str(eff_limits.pids_limit),
        "--read-only",
        "--tmpfs",
        f"/tmp:rw,nosuid,size={eff_limits.tmpfs_size}",
        "-v",
        f"{host_mount}:/workspace:rw",
        "-w",
        "/workspace",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONUTF8=1",
        "-e",
        "PYTHONIOENCODING=utf-8",
    ]
    if env and env.get("TMPDIR") == "/teloop-pytest":
        # Windows 绑定挂载不提供 Linux 匿名临时文件语义，pytest 捕获流必须在容器内存盘上。
        cmd.extend(["--tmpfs", f"/teloop-pytest:rw,nosuid,size={eff_limits.tmpfs_size}"])
    if env:
        for key, val in sorted(env.items()):
            cmd.extend(["-e", f"{key}={val}"])

    cmd.append(image)
    cmd.extend(inner_cmd)
    return cname, cmd


async def run_command_in_docker(
    inner_cmd: list[str],
    *,
    cwd: Path,
    timeout_sec: float,
    image: str = DEFAULT_DOCKER_IMAGE,
    limits: DockerSandboxLimits | None = None,
    env: dict[str, str] | None = None,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
) -> CommandResult:
    """在隔离短命 Docker 容器内异步执行命令，超时或任务取消时立即 `docker rm -f` 强杀容器。"""
    started = time.perf_counter()
    container_name, docker_cmd = build_docker_run_command(
        inner_cmd,
        cwd=cwd,
        image=image,
        limits=limits,
        env=env,
    )

    proc = await asyncio.create_subprocess_exec(
        *docker_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_task = asyncio.create_task(
        _read_stream_capped(proc.stdout, stdout_buf, max_stream_bytes)
    )
    stderr_task = asyncio.create_task(
        _read_stream_capped(proc.stderr, stderr_buf, max_stream_bytes)
    )

    timed_out = False
    killed_container = False

    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout_sec)
        await asyncio.gather(stdout_task, stderr_task)
    except asyncio.CancelledError:
        # 客户端断连或外层取消：必须先强杀远端容器，再清理本机 docker CLI 进程
        force_remove_container(container_name)
        kill_process_tree(proc.pid)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        stdout_task.cancel()
        stderr_task.cancel()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            pass
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise
    except asyncio.TimeoutError:
        timed_out = True
        killed_container = force_remove_container(container_name)
        kill_process_tree(proc.pid)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
        try:
            await asyncio.wait_for(
                asyncio.gather(stdout_task, stderr_task, return_exceptions=True),
                timeout=1.0,
            )
        except asyncio.TimeoutError:
            stdout_task.cancel()
            stderr_task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return CommandResult(
        exit_code=None if timed_out else proc.returncode,
        stdout=stdout_buf.decode("utf-8", errors="replace"),
        stderr=stderr_buf.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        killed_process_tree=killed_container,
        duration_ms=duration_ms,
    )

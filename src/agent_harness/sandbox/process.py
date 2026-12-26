"""沙盒内异步子进程执行与跨平台进程树强杀。

核心解决的问题：
在 Windows 上，直接调用 proc.kill() 往往只杀死外层 pytest 进程，
其派生的孙进程会残留后台继续占 CPU 或锁死沙盒文件。
因此超时后必须按整棵进程树强杀（Windows 使用 taskkill /F /T /PID，POSIX 使用 killpg）。
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


DEFAULT_MAX_STREAM_BYTES = 512 * 1024  # 单流最多保留 512KB，防止失控输出撑爆内存


class ProcessCleanupError(RuntimeError):
    """进程树或容器的退出无法确认，不能将该次取消记作回收成功。"""


class CommandResult(BaseModel):
    """沙盒内子进程执行的结构化结果。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    killed_process_tree: bool = False
    duration_ms: float = Field(default=0.0, ge=0.0)


def kill_process_tree(pid: int) -> bool:
    """按平台强杀指定 PID 及其全部子孙进程，返回是否已发出强杀信号。"""
    if pid <= 0:
        return False

    if os.name == "nt":
        result = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return result.returncode == 0

    try:
        # 启动时已独占进程组。即使组长刚退出也要杀掉仍持有管道的子进程。
        os.killpg(pid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
            return True
        except OSError:
            return False


async def start_process(cmd: list[str], **kwargs) -> tuple[asyncio.subprocess.Process, bool]:
    """即便取消与启动重叠，也取回 OS 进程句柄交由调用方清理。"""
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    launching = asyncio.create_task(asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **kwargs,
    ))
    try:
        return await asyncio.shield(launching), False
    except asyncio.CancelledError:
        return await launching, True


async def reap_process(
    proc: asyncio.subprocess.Process,
    readers: tuple[asyncio.Task, asyncio.Task],
    *,
    kill_tree: Callable[[int], bool] = kill_process_tree,
    drain: bool = False,
) -> bool:
    """回收已启动进程和两个读取任务。保留真实失败供上层判定终态。"""
    killed = False
    try:
        if proc.returncode is None or os.name != "nt":
            try:
                killed = await asyncio.to_thread(kill_tree, proc.pid)
            except (OSError, subprocess.TimeoutExpired):
                pass
        unconfirmed = not killed and proc.returncode is None
        try:
            if proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            unconfirmed = False
        await asyncio.wait_for(proc.wait(), timeout=5.0)
        if unconfirmed:
            raise ProcessCleanupError("无法确认整棵进程树退出")
        if drain:
            await asyncio.wait(readers, timeout=1.0)
        return killed
    except (OSError, TimeoutError) as exc:
        raise ProcessCleanupError("子进程回收失败") from exc
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


async def _read_stream_capped(
    stream: asyncio.StreamReader | None,
    buf: bytearray,
    max_bytes: int,
) -> None:
    """持续读取子进程输出管道并做上限截断，避免管道写满阻塞或 OOM。"""
    if stream is None:
        return
    truncated_notice_added = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = max_bytes - len(buf)
        if remaining > 0:
            buf.extend(chunk[:remaining])
        elif not truncated_notice_added:
            buf.extend(b"\n...[output exceeded stream cap and was truncated]...\n")
            truncated_notice_added = True


async def run_subprocess_in_sandbox(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_sec: float,
    env: dict[str, str] | None = None,
    inherit_env: bool = True,
    max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
) -> CommandResult:
    """在沙盒目录内异步执行命令，支持超时后整棵进程树强杀并保留已输出内容。"""
    started = time.perf_counter()

    merged_env = os.environ.copy() if inherit_env else {}
    # 强制子进程使用 UTF-8，避免 Windows 控制台默认 GBK 产生乱码
    merged_env["PYTHONUTF8"] = "1"
    merged_env["PYTHONIOENCODING"] = "utf-8"
    # 禁用 .pyc 字节码缓存：防止 Agent 在 1 秒内做等长替换（如 `-` -> `+`）后，
    # Python 因 .pyc 的 1 秒级 mtime 与文件字节数均未变化而误读旧缓存导致 pytest 假失败
    merged_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env:
        merged_env.update(env)

    proc, cancelled = await start_process(cmd, cwd=str(cwd), env=merged_env)

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    stdout_task = asyncio.create_task(
        _read_stream_capped(proc.stdout, stdout_buf, max_stream_bytes)
    )
    stderr_task = asyncio.create_task(
        _read_stream_capped(proc.stderr, stderr_buf, max_stream_bytes)
    )

    timed_out = False
    killed_tree = False

    try:
        if cancelled:
            raise asyncio.CancelledError
        async with asyncio.timeout(timeout_sec):
            await proc.wait()
            await asyncio.gather(stdout_task, stderr_task)
    except asyncio.CancelledError:
        await reap_process(proc, (stdout_task, stderr_task))
        raise
    except asyncio.TimeoutError:
        timed_out = True
        killed_tree = await reap_process(proc, (stdout_task, stderr_task), drain=True)

    duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return CommandResult(
        exit_code=None if timed_out else proc.returncode,
        stdout=stdout_buf.decode("utf-8", errors="replace"),
        stderr=stderr_buf.decode("utf-8", errors="replace"),
        timed_out=timed_out,
        killed_process_tree=killed_tree,
        duration_ms=duration_ms,
    )

"""构建两种来源的 wheel，在独立目录验证干净安装。"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
BIN = "Scripts" if os.name == "nt" else "bin"
EXE = ".exe" if os.name == "nt" else ""


def run(*args: str | Path, cwd: Path, expected: int = 0, timeout: int = 120) -> str:
    result = subprocess.run(
        args, cwd=cwd, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout,
    )
    output = result.stdout + result.stderr
    if result.returncode != expected:
        raise RuntimeError(f"{args} exited with {result.returncode}\n{output}")
    return output


def check_imports() -> None:
    import agent_harness

    installed = Path(sysconfig.get_path("purelib")).resolve()
    assert sys.prefix != sys.base_prefix and installed.is_relative_to(Path(sys.prefix).resolve())
    assert Path(agent_harness.__file__).resolve() == installed / "agent_harness" / "__init__.py"
    assert distribution("teloop").locate_file("").resolve() == installed
    assert (ROOT / "src").resolve() not in {Path(p).resolve() for p in sys.path}
    for name, module in sys.modules.items():
        if name.startswith("agent_harness.") and getattr(module, "__file__", None):
            assert Path(module.__file__).resolve().is_relative_to(installed), name


async def check_base() -> None:
    import agent_harness
    from agent_harness.tools import StdioMCPClient

    def cli(*args: str, expected: int = 0, command: str = "teloop") -> str:
        return run(Path(sys.executable).with_name(command + EXE), *args, cwd=Path.cwd(), expected=expected)

    for alias in ("teloop", "agent-harness"):
        assert "doctor" in cli("--help", command=alias)
    assert "NOT configured" in cli("doctor")
    assert "API Key" in cli("run", "--repo", ".", "--task", "检查运行配置", "-y", expected=1)
    if any(find_spec(dep) is None for dep in ("fastapi", "aiosqlite", "uvicorn")):
        assert "teloop[service]" in cli("serve", expected=2)
    package = Path(agent_harness.__file__).parent
    async with StdioMCPClient.for_readonly_sandbox(package) as client:
        assert {tool.name for tool in await client.list_tools()} == {"read_file", "grep"}
        result = await client.call_tool("read_file", {"path": "__init__.py"})
        assert result.ok and agent_harness.__version__ in result.content
    print("both CLI names, doctor, missing key and stdio MCP OK")


async def check_service() -> None:
    import httpx
    import uvicorn
    from agent_harness.server import create_app

    app = create_app(allowed_repo_roots=[Path.cwd()])
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Uvicorn did not start")
                    await asyncio.sleep(0.02)
                async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=10) as client:
                    home = (await client.get("/")).raise_for_status()
                    assert home.status_code == 200 and "运行控制台" in home.text
                    assert "--allowed-root" in home.text
                    status = (await client.get("/health")).raise_for_status().json()
                    assert status["status"] == "ok"
                    capabilities = status["capabilities"]
                    assert status["default_provider"] in capabilities["providers"]
                    assert "local" in capabilities["sandbox_modes"]
                    assert capabilities["benchmarks_present"] is False
                    for path in ("/api/v1/runs", "/api/v1/benchmarks"):
                        assert (await client.get(path)).raise_for_status().json() == []
                    blocked = await client.post(
                        "/api/v1/runs/stream", json={"repo_path": ".", "task": "检查运行配置"},
                    )
                    assert blocked.status_code == 400 and "API Key" in blocked.json()["detail"]
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)
    print("TCP home, health, capabilities, history, empty benchmarks and missing key OK")


def check_disconnect() -> None:
    import pytest

    # 原样复用现有断连用例。显式覆盖仓库 pytest 的 pythonpath=src。
    test = ROOT / "tests" / "test_server_sse.py"
    result = pytest.main([
        "-q", "-p", "no:cacheprovider", "--import-mode=importlib", "-o", "pythonpath=",
        f"{test}::test_client_disconnect_cancels_agent_cleans_sandbox_and_marks_sqlite_cancelled",
    ])
    assert result == pytest.ExitCode.OK


def smoke(work: Path) -> None:
    interpreter = (sys.executable, "-I", "-X", "utf8", "-m")
    cache = work / "deps"
    # 构建输入彼此隔离，避免本地旧 build、egg-info 或前一个构建的文件掩盖遗漏。
    for source in ("wheel", "sdist"):
        staging = work / "build" / source
        shutil.copytree(ROOT / "src", staging / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
        for filename in ("pyproject.toml", "README.md"):
            shutil.copy2(ROOT / filename, staging)
        options = ["--wheel"] if source == "wheel" else []  # build 默认从 sdist 重建 wheel
        run(*interpreter, "build", "--no-isolation", *options, cwd=staging)
    direct, = (work / "build" / "wheel" / "dist").glob("*.whl")
    rebuilt, = (work / "build" / "sdist" / "dist").glob("*.whl")
    assert len(list(rebuilt.parent.glob("*.tar.gz"))) == 1
    # 两种构建来源共用一次依赖下载；每个安装环境仅解析它声明的依赖。
    run(*interpreter, "pip", "wheel", "-w", cache, f"{direct}[service,dev]", cwd=work, timeout=900)
    for source, artifact in (("wheel", direct), ("sdist", rebuilt)):
        for variant in ("base", "service"):
            label = f"{source}-{variant}"
            venv, outside = work / label, work / f"中文 路径 {label}"
            outside.mkdir()
            run(*interpreter, "venv", "--without-pip", venv, cwd=outside)
            python = venv / BIN / ("python" + EXE)
            pip = (*interpreter, "pip", "--python", python)
            install = (*pip, "install", "--no-index", "--find-links", cache)
            run(*install, f"{artifact}[service]" if variant == "service" else artifact, cwd=outside)
            run(*pip, "check", cwd=outside)
            probe = (python, "-I", "-X", "utf8", SCRIPT, "--probe")
            print(label, run(*probe, variant, cwd=outside).strip(), flush=True)
            if variant == "service":
                run(*install, f"{artifact}[dev]", cwd=outside)
                print(label, "TCP disconnect", run(*probe, "disconnect", cwd=outside).strip(), flush=True)


def main() -> None:
    if sys.argv[1:2] == ["--probe"]:
        check_imports()
        if sys.argv[2] == "disconnect":
            check_disconnect()
        else:
            asyncio.run({"base": check_base, "service": check_service}[sys.argv[2]]())
        check_imports()
        return
    root = ROOT / ".tmp_sandbox" / "upgrade" / "b1"
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        # 即使从已配置开发环境执行，也不继承模型、密钥或源码导入路径。
        for name in list(os.environ):
            if name in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"} or name.startswith(
                ("AGENT_", "DEEPSEEK_", "QWEN_", "GROUP_MODEL_", "SILICONFLOW_", "ARK_", "OPENAI_")
            ):
                del os.environ[name]
        os.environ.update(
            TEMP=tmp, TMP=tmp, TMPDIR=tmp, PYTHONUTF8="1", PYTHONNOUSERSITE="1",
            PIP_DISABLE_PIP_VERSION_CHECK="1", NO_PROXY="127.0.0.1,localhost",
        )
        smoke(Path(tmp))


if __name__ == "__main__":
    main()

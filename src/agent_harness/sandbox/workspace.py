"""本地临时目录隔离沙盒与路径白名单校验。

职责：
1. 将目标任务仓库复制到独立临时目录，确保 Agent 任何修改不污染原项目。
2. 所有文件读写路径必须经过 resolve_path() 严格解析真实路径（展开 ../ 与符号链接），
   强制校验目标仍在沙盒根目录之内，拦截路径穿越攻击。
"""

from __future__ import annotations

from collections.abc import Callable
import configparser
from importlib.metadata import distributions
import os
import shutil
import stat
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_harness.sandbox.docker import DEFAULT_DOCKER_IMAGE, run_command_in_docker
from agent_harness.sandbox.patch import Changes, PRIVATE_NAMES, private_component
from agent_harness.sandbox.process import (
    DEFAULT_MAX_STREAM_BYTES,
    CommandResult,
    run_subprocess_in_sandbox,
)


if TYPE_CHECKING:
    from agent_harness.sandbox.candidate import FrozenBaseline


DEFAULT_IGNORE_NAMES: frozenset[str] = PRIVATE_NAMES | frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
    }
)


_PYTEST_ENV = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "USERPROFILE",
    "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "HOME", "USER", "USERNAME", "SHELL",
    "LANG", "LC_ALL", "LC_CTYPE", "TZ", "VIRTUAL_ENV", "CONDA_PREFIX", "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
})


def _pytest_config(root: Path, scratch: Path) -> Path:
    """只在项目根选择配置。--rootdir 本身不会阻止 pytest 继续向父目录查找配置。"""
    names = ["pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"]
    fallback = None
    toml = ["pytest.toml", ".pytest.toml"]
    native_toml = False
    if any((root / p).is_file() for p in (*toml, "pyproject.toml")):
        installed = next(distributions(name="pytest"), None)
        native_toml = installed is not None and int(installed.version.split(".")[0]) >= 9
        if native_toml:
            names[:0] = toml
    for name in names:
        path = root / name
        if not path.is_file():
            continue
        if path.is_symlink() or path.resolve().parent != root:
            raise PathViolationError("pytest 配置必须来自当前工作副本")
        try:
            if name == "pyproject.toml":
                with path.open("rb") as stream:
                    tool = tomllib.load(stream).get("tool", {})
                options = tool.get("pytest") if isinstance(tool, dict) else None
                if options is None or (not native_toml and isinstance(options, dict) and "ini_options" not in options):
                    fallback = path
                    continue
            if name in {"setup.cfg", "tox.ini"}:
                cfg = configparser.ConfigParser(interpolation=None, strict=False)
                with path.open(encoding="utf8") as stream:
                    cfg.read_file(stream)
                if not cfg.has_section("pytest") and not (name == "setup.cfg" and cfg.has_section("tool:pytest")):
                    continue
        except (configparser.Error, tomllib.TOMLDecodeError, UnicodeError):
            # 无法解码的配置仍明确交给 pytest 报错，避免跳过仓库自己的设置。
            return path
        return path
    if fallback is not None:
        return fallback
    empty = scratch / "pytest.ini"
    empty.write_text("[pytest]\n", encoding="utf8")
    return empty


class SandboxInitError(RuntimeError):
    """沙盒初始化失败（底层环境或源仓库不可用，应直接熔断停止）。"""


class PathViolationError(PermissionError):
    """文件路径越界（尝试访问沙盒根目录之外的路径或符号链接目标）。"""


def _handle_remove_readonly(func: Any, path: str, _exc: Any) -> None:
    """Windows 下清理只读文件（如只读缓存或索引）时的兜底处理。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


class SandboxWorkspace:
    """单次任务运行的隔离临时工作区。"""

    def __init__(
        self,
        source_repo: str | Path,
        *,
        prefix: str = "agent-harness-",
        ignore_names: frozenset[str] = DEFAULT_IGNORE_NAMES,
        exclude_path: Callable[[Path], bool] | None = None,
        mode: str = "local",
        docker_image: str = DEFAULT_DOCKER_IMAGE,
        work_parent: Path | None = None,
        cleanup_owned_copy: bool = False,
        _existing_root: Path | None = None,
    ) -> None:
        if mode not in {"local", "docker"}:
            raise ValueError(f"不支持的沙盒模式: {mode!r}（仅支持 'local' 或 'docker'）")
        self.source_repo = Path(source_repo)
        self.prefix = prefix
        self.ignore_names = ignore_names
        self.exclude_path = exclude_path
        self.mode = mode
        self.docker_image = docker_image
        self.work_parent = work_parent
        self.cleanup_owned_copy = cleanup_owned_copy
        self._temp_root: Path | None = None
        self._repo_root: Path | None = _existing_root.resolve() if _existing_root else None
        self._owns_dir = _existing_root is None
        self.changes: Changes = {}
        self.baseline: FrozenBaseline | None = None

    def freeze_baseline(self, *, development: bool = False) -> None:
        """工具开始运行前复制实际可见的文件，冻结后不再读取用户工作树。"""
        from agent_harness.sandbox.candidate import FrozenBaseline

        if self.baseline is not None or self.changes or self._temp_root is None:
            raise SandboxInitError("必须在新隔离副本首次编辑之前冻结基线")
        self.baseline = FrozenBaseline.capture(self, self._temp_root / "baseline", development=development)

    @classmethod
    def from_existing_dir(
        cls,
        root: str | Path,
        *,
        mode: str = "local",
        docker_image: str = DEFAULT_DOCKER_IMAGE,
        work_parent: Path | None = None,
    ) -> SandboxWorkspace:
        """基于已有隔离目录构造沙盒（cleanup 不会删除该目录，便于测试与外部托管）。"""
        root_path = Path(root)
        if not root_path.exists() or not root_path.is_dir():
            raise SandboxInitError(f"目标目录不存在或不是文件夹: {root_path}")
        return cls(
            source_repo=root_path,
            mode=mode,
            docker_image=docker_image,
            work_parent=work_parent,
            _existing_root=root_path,
        )

    @property
    def root(self) -> Path:
        """返回已解析的沙盒工作区绝对根路径。"""
        if self._repo_root is None:
            raise SandboxInitError("沙盒尚未初始化，请先调用 setup() 或使用 with 上下文。")
        return self._repo_root

    def setup(self) -> Path:
        """复制源仓库到全新临时目录，并返回隔离后的根目录路径。"""
        if self._repo_root is not None:
            return self._repo_root

        if not self.source_repo.exists() or not self.source_repo.is_dir():
            raise SandboxInitError(f"源仓库不存在或不是目录: {self.source_repo}")

        try:
            def exclude(folder: str, names: list[str]) -> set[str]:
                # 复制前过滤链接，避免 copytree 跟随指向仓库外的目录或文件。
                return {n for n in names if n in self.ignore_names
                        or (self.exclude_path is not None and self.exclude_path(Path(folder) / n))
                        or private_component(n, root=Path(folder) == self.source_repo)
                        or (Path(folder) / n).is_symlink()
                        or (os.name == "nt" and os.lstat(Path(folder) / n).st_file_attributes
                            & stat.FILE_ATTRIBUTE_REPARSE_POINT)}

            temp_dir = Path(tempfile.mkdtemp(prefix=self.prefix, dir=self.work_parent))
            self._temp_root = temp_dir
            repo_copy = temp_dir / "repo"
            shutil.copytree(
                self.source_repo,
                repo_copy,
                ignore=exclude,
                symlinks=False,
            )
        except OSError as exc:
            self.cleanup()
            raise SandboxInitError(f"初始化隔离沙盒失败: {exc}") from exc

        self._repo_root = repo_copy.resolve()
        return self._repo_root

    def cleanup(self) -> None:
        """清理临时沙盒目录（仅清理自己创建的目录，带 Windows 短暂文件锁重试）。"""
        if not self._owns_dir or self._temp_root is None:
            return

        target = self._temp_root
        self._temp_root = None
        self._repo_root = None
        self.baseline = None

        # 托管目录仅由持有对应根锁的服务校验并统一清理，包含验收副本。
        if (self.work_parent is not None and not self.cleanup_owned_copy) or not target.exists():
            return

        # Windows 上子进程刚被强杀时，文件句柄释放可能有几十毫秒延迟，做有限次短重试
        for attempt in range(4):
            try:
                shutil.rmtree(target, onerror=_handle_remove_readonly)
                return
            except OSError:
                if attempt == 3:
                    shutil.rmtree(target, ignore_errors=True)
                    return
                time.sleep(0.1 * (attempt + 1))

    def resolve_path(self, target: str | Path, *, must_exist: bool = False) -> Path:
        """将任意路径解析为真实绝对路径，并严格校验其位于沙盒根目录内。

        防护范围：
        - 相对路径穿越（如 ../../.env）
        - 绝对路径逃逸与 Windows 跨盘符路径（如 C:\\Windows\\win.ini）
        - 符号链接指向沙盒外部（通过 resolve() 追踪真实目标）
        """
        root = self.root
        raw_str = str(target).strip()
        if not raw_str or "\x00" in raw_str:
            raise PathViolationError(f"非法路径参数: {target!r}")

        raw_path = Path(raw_str)
        candidate = raw_path if raw_path.is_absolute() else (root / raw_path)

        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise PathViolationError(f"路径解析失败: {target!r} ({exc})") from exc

        if not resolved.is_relative_to(root):
            raise PathViolationError(
                f"路径越界拦截: {target!r} 解析为 {resolved}，超出沙盒目录 {root}"
            )
        if any(private_component(part, root=i == 0) for i, part in enumerate(resolved.relative_to(root).parts)):
            raise PathViolationError("禁止访问私有目录、凭据或隐藏验收材料")

        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"沙盒内未找到路径: {target}")

        return resolved

    def to_relative_posix(self, path: Path) -> str:
        """将沙盒内绝对路径转为统一的 POSIX 相对路径，方便展示给模型。"""
        return path.resolve(strict=False).relative_to(self.root).as_posix()

    async def run_pytest(
        self,
        pytest_args: list[str],
        *,
        timeout_sec: float,
        max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
    ) -> CommandResult:
        """按当前沙盒模式（local / docker）在隔离工作区内执行 pytest。"""
        # 缓存、tmp_path、构建临时文件在一次调用结束时清除，不计入下一次验收。
        if self.mode == "docker":
            path = "/teloop-pytest"
            return await run_command_in_docker(
                ["python", "-m", "pytest", "-o", f"cache_dir={path}/pytest_cache", *pytest_args],
                cwd=self.root,
                timeout_sec=timeout_sec,
                image=self.docker_image,
                env={"TMP": path, "TEMP": path, "TMPDIR": path},
                max_stream_bytes=max_stream_bytes,
            )
        with tempfile.TemporaryDirectory(prefix=".teloop-pytest-", dir=self.work_parent) as path:
            env = {key: value for key, value in os.environ.items() if key.upper() in _PYTEST_ENV}
            env.update(TMP=path, TEMP=path, TMPDIR=path)
            config = _pytest_config(self.root, Path(path))
            options = ["-m", "pytest", "-c", str(config), "--rootdir=.", "--confcutdir=.",
                       "-o", f"cache_dir={path}/pytest_cache", *pytest_args]
            return await run_subprocess_in_sandbox(
                [sys.executable, *options],
                cwd=self.root,
                timeout_sec=timeout_sec,
                env=env,
                inherit_env=False,
                max_stream_bytes=max_stream_bytes,
            )

    def __enter__(self) -> SandboxWorkspace:
        self.setup()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()

    async def __aenter__(self) -> SandboxWorkspace:
        self.setup()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()

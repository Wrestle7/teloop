"""从指定的公共 Git 对象读取盲测题的生产文件。禁止 checkout、过滤器和隐式网络。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import tomllib

from agent_harness.sandbox.candidate import is_test_rel_path
from agent_harness.sandbox.patch import private_component
from agent_harness.sandbox.workspace import DEFAULT_IGNORE_NAMES
from scripts.study_report import require

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / ".tmp_sandbox/upgrade"
CACHE = WORK / "blind_sources"
MAX_BYTES = 32 * 1024 * 1024


def _windows_reserved(part: str) -> bool:
    # 归档可能在 Linux 上生成、在 Windows 上还原。ntpath 从 Python 3.13 起提供此检查。
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def check_path(name: str) -> None:
    """Linux 上同样拒绝不便在 Windows 安全还原的路径和项目保留名。"""
    path = PurePosixPath(name)
    require(path.parts and name == "/".join(path.parts) and not path.is_absolute()
            and not re.search(r'[\x00-\x1f<>:"\\|?*]', name), f"非法 Git 路径 {name!r}")
    for index, part in enumerate(path.parts):
        low = part.casefold()
        require(part == part.rstrip(". ") and not _windows_reserved(part)
                and not low.startswith((".env", ".git")) and low not in DEFAULT_IGNORE_NAMES
                and not private_component(low, root=index == 0)
                and low not in {"acceptance", "requirements_public", "agents.md", "task.json",
                                "tests", "test", "benchmarks", "benchmarks_real", "conftest.py"},
                f"拒绝保留路径 {name!r}")
    require(not is_test_rel_path(name), f"禁止导出上游测试 {name!r}")


def check_names(names) -> None:
    spelling = {}
    for name in names:
        check_path(name)
        path = PurePosixPath(name)
        for item in (path, *path.parents):
            key = str(item).casefold()
            require(spelling.setdefault(key, item) == item, f"文件名大小写冲突 {name!r}")


def _environment() -> dict[str, str]:
    keep = {"PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG"}
    return dict({key: value for key, value in os.environ.items() if key.upper() in keep},
                GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
                GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")


def git(cache: Path, *args: str, data: bytes | None = None, crlf: bool = False) -> bytes:
    return subprocess.check_output(
        ["git", "--no-replace-objects", "--literal-pathspecs", "--git-dir=" + str(cache),
         "-c", "protocol.allow=never", "-c", f"core.autocrlf={str(crlf).lower()}", *args],
        env=_environment(), input=data, timeout=60,
    )


def open_cache(upstream: str, *, fetch: bool = False, directory: Path = CACHE) -> Path:
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*", upstream),
            "上游必须是 GitHub 的 owner/name")
    repo = upstream.split("/")[1].lower()
    check_path(repo)
    cache = directory / (repo + ".git")
    require(cache.resolve() == cache.absolute(), "禁止缓存链接或路径重定向")
    require(not fetch or cache.resolve().is_relative_to(WORK), "只允许在当前项目缓存目录下载")
    remote = f"https://github.com/{upstream}.git"
    if not cache.exists() and fetch:
        directory.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
             "-c", "credential.helper=", "clone", "--bare", "--quiet", "--", remote, str(cache)],
            env=_environment(), check=True, timeout=600,
        )
    require(cache.is_dir(), f"缺少 {repo} 的 bare 缓存，可显式传入 --fetch 下载")
    for name in ("config", "objects", "refs", "objects/pack"):
        path = cache / name
        require(path.resolve() == path.absolute(), f"{repo} 的 Git 缓存路径被重定向")
    require(not any((cache / name).exists() for name in ("info/grafts", "objects/info/alternates",
                                                        "objects/info/http-alternates")),
            f"{repo} 使用了外部对象或替换提交关系")
    require(git(cache, "rev-parse", "--is-bare-repository").strip() == b"true", f"{repo} 不是 bare 缓存")
    url = git(cache, "config", "--local", "--no-includes", "--get-all", "remote.origin.url").decode().strip()
    require(url.casefold() in {remote.casefold(), remote[:-4].casefold()}, f"{repo} 来源与清单不符")
    return cache


@dataclass(frozen=True)
class Blob:
    oid: str
    size: int


def ls_tree(cache: Path, rev: str, paths: list[str]) -> dict[str, Blob]:
    check_names(paths)
    require(re.fullmatch("[a-f0-9]{40}", rev) and paths, "必须指定完整提交和非空范围")
    entries = {}
    raw = git(cache, "ls-tree", "-rlz", "--full-tree", rev, "--", *paths)
    for line in raw.rstrip(b"\0").split(b"\0") if raw else ():
        meta, path = line.split(b"\t", 1)
        mode, kind, oid, size = meta.decode("ascii").split()
        name = path.decode("utf8")
        require(mode in {"100644", "100755"} and kind == "blob" and name not in entries,
                f"仅接受唯一普通文件 {name!r} ({mode})")
        entries[name] = Blob(oid, int(size))
    check_names(entries)
    require(sum(entry.size for entry in entries.values()) <= MAX_BYTES, "选定 Git 文件过大")
    for path in paths:
        require(any(name == path or name.startswith(path + "/") for name in entries),
                f"指定路径不存在 {path}")
    return entries


def batch(cache: Path, entries: dict[str, Blob]) -> dict[str, bytes]:
    request = "".join(blob.oid + "\n" for blob in entries.values()).encode("ascii")
    stream = io.BytesIO(git(cache, "cat-file", "--batch", data=request))
    files = {}
    for name, blob in entries.items():
        header = f"{blob.oid} blob {blob.size}\n".encode("ascii")
        require(stream.readline() == header, f"{name} 对象类型、标识或长度不符")
        data = stream.read(blob.size)
        identity = hashlib.sha1(f"blob {blob.size}\0".encode() + data, usedforsecurity=False).hexdigest()
        require(stream.read(1) == b"\n" and identity == blob.oid, f"{name} 对象内容不符")
        if PurePosixPath(name).name == "pyproject.toml":
            require("pytest" not in tomllib.loads(data.decode()).get("tool", {}), "不导出上游 pytest 配置")
        files[name] = data
    require(not stream.read(), "Git 返回多余对象")
    return files


def source_files(case: dict, cache: Path) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """只返回父版本生产树和实际变动的 Python 实现，二者都不含其他评测材料。"""
    base, fix, include = case["base"], case["fix"], case["include"]
    require(re.fullmatch("[a-f0-9]{40}", fix) and re.fullmatch("[a-f0-9]{40}", base),
            "必须使用完整 Git SHA")
    require(git(cache, "rev-list", "-1", "--parents", fix).decode().split() == [fix, base],
            f"{case['id']} 修复必须来自指定的唯一父提交")
    parent = ls_tree(cache, base, include)
    fixed = ls_tree(cache, fix, include)
    changed = {p for p in parent.keys() | fixed.keys()
               if p.endswith(".py") and parent.get(p) != fixed.get(p)}
    require(changed and changed == set(case["changed"]) and len(changed) == len(case["changed"]),
            f"{case['id']} 实际 Python 实现变化与声明不同 {sorted(changed)}")
    require(changed <= fixed.keys(), "当前补丁协议不支持删除生产文件")
    return batch(cache, parent), batch(cache, {p: fixed[p] for p in sorted(changed)})

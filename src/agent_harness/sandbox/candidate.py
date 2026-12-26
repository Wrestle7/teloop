"""冻结实际工作副本的基线，按登记的前后字节重新组装待验收版本。"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from configparser import ConfigParser, Error as IniError
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from types import MappingProxyType

from agent_harness.sandbox.patch import (
    candidate_id, change_hashes, checked_path, manifest_digest, private_component,
)
from agent_harness.sandbox.workspace import DEFAULT_IGNORE_NAMES, SandboxWorkspace


def is_test_rel_path(rel_posix: str) -> bool:
    path = PurePosixPath(rel_posix.replace("\\", "/").strip("/").lower())
    if not path.parts:
        return False
    return (
        path.name in {"conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml"}
        or path.as_posix() == "task.json"
        or (path.name.startswith("test_") and path.suffix == ".py")
        or path.name.endswith("_test.py")
        or path.parts[0] == "acceptance"
        or bool({"tests", "test", "hidden_tests"}.intersection(path.parent.parts))
    )


class CandidateDrift(ValueError):
    def __init__(self, files: list[str], reason: str | None = None):
        self.files = sorted(set(files))
        self.reason = reason or (
            "test_tampered" if any(is_test_rel_path(p) for p in files) else "candidate_drift"
        )
        super().__init__("候选版本存在未登记变更 " + "、".join(self.files))


def _unsafe(path: Path) -> bool:
    return path.is_symlink() or (
        os.name == "nt" and bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def tree_hashes(root: Path, *, source: bool = False, hidden: bool = False) -> dict[str, str]:
    """按相对路径校验实际字节。源目录采用与复制相同的排除规则，运行期新增的私有目录直接报错。"""
    if not root.is_dir() or _unsafe(root):
        raise CandidateDrift(["."])
    result = {}
    for folder, dirs, files in os.walk(root, onerror=_unreadable):
        parent = Path(folder)
        for name in dirs.copy() + files:
            path = parent / name
            rel = path.relative_to(root).as_posix()
            private = private_component(name, root=parent == root) and not (hidden and rel == "hidden_tests")
            if source and (private or name in DEFAULT_IGNORE_NAMES or _unsafe(path)):
                if name in dirs:
                    dirs.remove(name)
                continue
            if private or _unsafe(path):
                raise CandidateDrift([rel])
            if name in dirs:
                continue
            if not path.is_file():
                raise CandidateDrift([rel])
            with path.open("rb") as handle:
                result[rel] = hashlib.file_digest(handle, "sha256").hexdigest()
    return result


def _unreadable(exc: OSError) -> None:
    raise exc


def _assert_tree(root: Path, expected: Mapping[str, str], *, hidden: bool = False) -> None:
    actual = tree_hashes(root, hidden=hidden)
    differences = [p for p in actual.keys() | expected.keys() if actual.get(p) != expected.get(p)]
    if differences:
        raise CandidateDrift(differences)


def _user_checks(repo: Path, known: Mapping[str, str]) -> tuple[str, ...]:
    """只读比较暂存、未暂存和未跟踪的测试路径，不读取或修改索引内容。"""
    if not (repo / ".git").exists():
        return ()
    changed = set()
    for command in (["ls-files", "--modified", "--others", "--exclude-standard"],
                    ["diff", "--cached", "--name-only", "--no-renames"]):
        names = subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(repo), *command, "-z"], timeout=10,
        )
        changed.update(os.fsdecode(p) for p in names.split(b"\0") if p)
    return tuple(sorted(rel for rel in changed.intersection(known) if is_test_rel_path(rel)))


@dataclass(frozen=True, slots=True)
class FrozenBaseline:
    root: Path = field(repr=False)
    files: Mapping[str, str] = field(repr=False)
    development: bool
    user_checks: tuple[str, ...]

    @classmethod
    def capture(cls, box: SandboxWorkspace, dest: Path, *, development: bool) -> FrozenBaseline:
        files = tree_hashes(box.root)
        shutil.copytree(box.root, dest, symlinks=True)
        _assert_tree(dest, files)
        return cls(dest, MappingProxyType(files), development,
                   _user_checks(box.source_repo, files) if development else ())


def _pytest_settings(name: str, content: bytes | None) -> object:
    if not content:
        return {}
    if name == "pyproject.toml":
        return tomllib.load(io.BytesIO(content)).get("tool", {}).get("pytest", {})
    parser = ConfigParser(interpolation=None, strict=False)
    parser.read_string(content.decode("utf-8-sig"))
    return {key: dict(parser[key]) for key in ("pytest", "tool:pytest") if key in parser}


def _protect_settings(path: str, before: bytes | None, after: bytes) -> None:
    name = PurePosixPath(path).name.lower()
    if name not in {"pyproject.toml", "setup.cfg", "tox.ini"}:
        return
    try:
        changed = _pytest_settings(name, before) != _pytest_settings(name, after)
    except (IniError, ValueError, AttributeError) as exc:
        raise CandidateDrift([path], "invalid_test_config") from exc
    if changed:
        raise CandidateDrift([path], "test_tampered")


@dataclass(frozen=True, slots=True)
class Candidate:
    base: FrozenBaseline
    changes: Mapping[str, tuple[bytes | None, bytes]] = field(repr=False)
    mode: str
    image: str
    baseline_digest: str
    changes_digest: str
    tests_digest: str
    environment_digest: str
    work_parent: Path | None = field(default=None, repr=False, compare=False)

    @property
    def digest(self) -> str:
        return candidate_id(self.baseline_digest, self.changes_digest)

    @property
    def test_changes(self) -> tuple[str, ...]:
        return tuple(sorted(p for p in self.changes if is_test_rel_path(p)))

    def _expected(self, *, baseline: bool = False, original_tests: bool = False) -> dict[str, str]:
        files = dict(self.base.files)
        if not baseline:
            files.update({
                rel: hashlib.sha256(data).hexdigest() for rel, (_, data) in self.changes.items()
                if not (original_tests and is_test_rel_path(rel))
            })
        return files

    @contextmanager
    def workspace(self, *, baseline: bool = False, original_tests: bool = True,
                  hidden_root: Path | None = None, hidden_digest: str | None = None) -> Iterator[SandboxWorkspace]:
        """每次检查都使用新副本。原合约优先使用启动时的测试，开发自测单独运行。"""
        expected = self._expected(baseline=baseline, original_tests=original_tests)
        with tempfile.TemporaryDirectory(prefix="teloop-check-", dir=self.work_parent) as work:
            root = Path(work).resolve() / "repo"
            shutil.copytree(self.base.root, root, symlinks=True)
            _assert_tree(root, self.base.files)
            if not baseline:
                for rel, (_, data) in self.changes.items():
                    if original_tests and is_test_rel_path(rel):
                        continue
                    target = checked_path(root, rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            if hidden_root is not None:
                holdout = tree_hashes(hidden_root, source=True)
                if hidden_digest is not None and manifest_digest(holdout) != hidden_digest:
                    raise CandidateDrift(["hidden_tests"], "hidden_tests_drift")
                expected.update({f"hidden_tests/{path}": h for path, h in holdout.items()})
                (root / "hidden_tests").mkdir()
                for rel in holdout:
                    target = checked_path(root / "hidden_tests", rel)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(hidden_root / rel, target, follow_symlinks=False)
            _assert_tree(root, expected, hidden=hidden_root is not None)
            yield SandboxWorkspace.from_existing_dir(
                root, mode=self.mode, docker_image=self.image, work_parent=self.work_parent,
            )
            _assert_tree(root, expected, hidden=hidden_root is not None)


def freeze_candidate(box: SandboxWorkspace) -> Candidate:
    """校验首次写前字节和当前工作树。离线回放若没有预先冻结，则检查已装配的现状。"""
    base = box.baseline
    if base is None:
        base = FrozenBaseline(box.root, MappingProxyType(tree_hashes(box.root)), False, ())
    net = {}
    if box.baseline is not None:
        for path, (before, after) in box.changes.copy().items():
            try:
                checked_path(box.root, path)
            except ValueError as exc:
                raise CandidateDrift([path]) from exc
            if base.files.get(path) != (hashlib.sha256(before).hexdigest() if before is not None else None):
                raise CandidateDrift([path])
            if before == after:
                continue
            if is_test_rel_path(path) and not base.development:
                raise CandidateDrift([path], "test_tampered")
            _protect_settings(path, before, after)
            net[path] = (before, after)
    checks = {p: h for p, h in base.files.items() if is_test_rel_path(p)}
    environment = {"mode": box.mode, "image": box.docker_image} if box.mode == "docker" else {
        "mode": box.mode, "python": sys.version, "executable": sys.executable,
    }
    candidate = Candidate(
        base, MappingProxyType(net), box.mode, box.docker_image, manifest_digest(dict(base.files)),
        manifest_digest(change_hashes(net)), manifest_digest(checks), manifest_digest(environment), box.work_parent,
    )
    _assert_tree(box.root, candidate._expected())
    return candidate

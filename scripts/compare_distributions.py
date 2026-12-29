"""用同一份源码、不同的构建配置检查直接 wheel 和 sdist 重建结果。"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile


def check_archive(path: Path, expected: dict[str, str]) -> dict:
    if path.suffix == ".whl":
        with zipfile.ZipFile(path) as archive:
            actual = {
                name: sha256(archive.read(name)).hexdigest()
                for name in archive.namelist()
                if name.startswith("agent_harness/") and not name.endswith("/")
            }
    else:
        with tarfile.open(path) as archive:
            actual = {
                entry.name.split("/", 2)[2]: sha256(archive.extractfile(entry).read()).hexdigest()
                for entry in archive
                if entry.isfile() and entry.name.split("/")[1:3] == ["src", "agent_harness"]
            }
    return {
        "bytes": path.stat().st_size,
        "package_files": len(actual),
        "missing": sorted(expected.keys() - actual.keys()),
        "extra": sorted(actual.keys() - expected.keys()),
        "changed": sorted(k for k in expected.keys() & actual.keys() if expected[k] != actual[k]),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="包含 README.md 和 src 的干净源码目录")
    parser.add_argument("configs", type=Path, nargs="+", help="可信的 pyproject.toml 文件")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    inputs = source / "src" / "agent_harness"
    expected = {
        path.relative_to(source / "src").as_posix(): sha256(path.read_bytes()).hexdigest()
        for path in inputs.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    pages = {name for name in expected if name.endswith(".html")}
    if pages != {"agent_harness/server/static/chat.html"}:
        raise ValueError("网页资源应只包含统一对话首页")

    work = Path(__file__).resolve().parents[1] / ".tmp_sandbox" / "upgrade" / "a1"
    work.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="build-", dir=work))
    env = {**os.environ, "TMPDIR": str(run), "TEMP": str(run), "TMP": str(run)}
    print(f"output={run}", flush=True)
    for index, config in enumerate(args.configs):
        case = run / str(index)
        report = {}
        for kind in ("direct", "rebuilt"):
            # 使用独立目录，排除前一次构建残留的 egg-info、SOURCES.txt 和 build 目录。
            src = case / kind
            shutil.copytree(inputs, src / "src" / "agent_harness", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy2(source / "README.md", src)
            shutil.copy2(config, src / "pyproject.toml")
            cmd = [sys.executable, "-m", "build", "--no-isolation"]
            if kind == "direct":
                cmd.append("--wheel")
            with (case / f"{kind}.log").open("wb") as log:
                subprocess.run(cmd, cwd=src, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
            wheel, = (src / "dist").glob("*.whl")
            report[kind] = check_archive(wheel, expected)
            if kind == "rebuilt":
                sdist, = (src / "dist").glob("*.tar.gz")
                report["sdist"] = check_archive(sdist, expected)
        print(index, config, json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()

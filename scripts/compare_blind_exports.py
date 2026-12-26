"""同一批父版本与修复范围上比较 Git ZIP 和逐对象读取。只在内存中导出，不执行上游代码。"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import stat
from statistics import median
import time
import zipfile

from scripts.blind_git import CACHE, MAX_BYTES, WORK, batch, check_names, git, ls_tree, open_cache
from scripts.blind_suite import NUMBERS, read_case
from scripts.study_report import require

COMPOSER = "d188823570c1b64623d06a411133076d1ddf38d1"
GIT = "b8df996a24bc06948c56486b388fbc1434fcb18b"


def archive(cache: Path, rev: str, paths: list[str], *, crlf: bool = False) -> dict[str, bytes]:
    check_names(paths)
    data = git(cache, "archive", "--format=zip", rev, "--", *paths, crlf=crlf)
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        entries = [item for item in source.infolist() if not item.is_dir()]
        check_names(item.filename for item in entries)
        require(sum(item.file_size for item in entries) <= MAX_BYTES, "ZIP 解压内容过大")
        require(len({item.filename for item in entries}) == len(entries), "ZIP 中存在重复路径")
        for item in entries:
            mode = item.external_attr >> 16
            require(not mode or stat.S_ISREG(mode), f"ZIP 非普通文件 {item.filename} {oct(mode)}")
        return {item.filename: source.read(item) for item in entries}


def compare(numbers: list[str], cache: Path, rounds: int) -> dict:
    cases = [read_case(n) for n in numbers]
    repos = {name: open_cache(name, directory=cache) for name in sorted({c["upstream"] for c in cases})}
    jobs = [(repos[case["upstream"]], case[rev], case[paths]) for case in cases
            for rev, paths in (("base", "include"), ("fix", "changed"))]
    changed = missing = count = size = 0
    timings = {"archive": [], "batch": []}
    for index in range(rounds + 1):
        elapsed = dict.fromkeys(timings, 0.0)
        for position, (repo, rev, paths) in enumerate(jobs):
            order = list(timings) if (index + position) % 2 == 0 else list(reversed(timings))
            for method in order:
                start = time.perf_counter()
                entries = ls_tree(repo, rev, paths)
                if method == "batch":
                    files = batch(repo, entries)
                else:
                    files = archive(repo, rev, paths)
                    require(files.keys() == entries.keys(), "ZIP 内容与 Git 路径不一致")
                    for name, data in files.items():
                        identity = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False)
                        require(identity.hexdigest() == entries[name].oid, f"ZIP 与 Git 对象不一致 {name}")
                elapsed[method] += 1000 * (time.perf_counter() - start)
            if index == 0:
                windows = archive(repo, rev, paths, crlf=True)
                count += len(files)
                size += sum(map(len, files.values()))
                missing += len(files.keys() ^ windows.keys())
                changed += sum(files[n] != windows[n] for n in files.keys() & windows.keys())
        if index:
            for method in timings:
                timings[method].append(round(elapsed[method], 2))
    return dict(ids=numbers, jobs=len(jobs), files=count, bytes=size, crlf_changed=changed,
                crlf_missing=missing, elapsed_ms=timings, median_ms={k: median(v) for k, v in timings.items()})


def edge_cases(directory: Path) -> dict:
    composer = open_cache("composer/composer", directory=directory)
    repo = open_cache("git/git", directory=directory)
    paths = ["README.md", "LICENSE"]
    direct = batch(composer, ls_tree(composer, COMPOSER, paths))
    exported = archive(composer, COMPOSER, paths)
    require(direct.keys() - exported.keys() == {"README.md"} and direct["LICENSE"] == exported["LICENSE"],
            "Composer 实际导出范围不符")
    rejected = []
    for method in (archive, ls_tree):
        try:
            method(repo, GIT, ["README.md", "RelNotes"])
        except ValueError as exc:
            require("RelNotes" in str(exc) and "120" in str(exc), "未核实 Git 符号链接类型")
            rejected.append(method.__name__)
    require(len(rejected) == 2, "未拒绝 Git 符号链接")
    return dict(composer=COMPOSER, archive=sorted(exported), batch=sorted(direct),
                git=GIT, symlink_rejected=rejected)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", choices=NUMBERS, nargs="+", default=NUMBERS)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--cache", type=Path, default=CACHE)
    parser.add_argument("--probes", type=Path, help="包含两份额外公开 Git 样本的 bare 缓存")
    args = parser.parse_args()
    require(args.rounds >= 1 and len(set(args.ids)) == len(args.ids), "需要正数轮次和唯一题号")
    require(args.cache.resolve().is_relative_to(WORK), "缓存必须位于工作目录内")
    result = {}
    if args.probes:
        require(args.probes.resolve().is_relative_to(WORK), "探针缓存必须位于工作目录内")
        result["edge_cases"] = edge_cases(args.probes.resolve())
    result["comparison"] = compare(list(args.ids), args.cache.resolve(), args.rounds)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

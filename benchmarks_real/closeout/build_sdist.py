"""在独立副本真实构建源码包。仅用于第 15、16 题的公开验收。"""
from contextlib import chdir
from pathlib import Path
import pydoc
import shutil
import sys
import tarfile
from tempfile import TemporaryDirectory

import pytest


@pytest.fixture(scope="module")
def distribution():
    source = Path.cwd()
    wheel, = (source / "acceptance/tests").glob("*.whl")
    sys.path.insert(0, str(wheel))
    from flit_core.buildapi import build_sdist

    with TemporaryDirectory(dir=source) as work:
        root = Path(work)
        copy = root / "source"
        shutil.copytree(source, copy, ignore=shutil.ignore_patterns(root.name, "__pycache__", ".pytest_cache"))
        if (copy / "more_itertools").is_dir():
            import more_itertools

            # 父提交没有构建后的文档。用真实模块生成一份 HTML，使错误包含规则可被观测。
            built = copy / "docs/_build/html"
            built.mkdir(parents=True, exist_ok=True)
            html = pydoc.HTMLDoc().docmodule(more_itertools)
            (built / "more_itertools.html").write_text(html, encoding="utf8")
        with chdir(copy):
            filename = build_sdist(str(root))
        with tarfile.open(root / filename) as archive:
            entries = {m.name.partition("/")[2]: m for m in archive if m.isfile()}
            yield archive, entries

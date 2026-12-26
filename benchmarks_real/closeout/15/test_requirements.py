from pathlib import Path

import pytest


@pytest.mark.parametrize("folder", ["tests", "docs", "requirements"])
def test_materials(distribution, folder):
    archive, files = distribution
    sources = [p for p in Path(folder).rglob("*") if p.is_file() and "_build" not in p.parts
               and "__pycache__" not in p.parts]
    assert sources
    for path in sources:
        assert path.as_posix() in files
        assert archive.extractfile(files[path.as_posix()]).read() == path.read_bytes()


def test_helpers(distribution):
    _, files = distribution
    assert {"Makefile", "MANIFEST.in", "setup.cfg", "tox.ini"} <= files.keys()


def test_ci(distribution):
    _, files = distribution
    assert {".github/workflows/python-app.yml", ".readthedocs.yaml"} <= files.keys()


def test_no_built_docs(distribution):
    _, files = distribution
    assert not any(name.startswith("docs/_build/") for name in files)


def test_package(distribution):
    _, files = distribution
    assert {"LICENSE", "pyproject.toml", "more_itertools/__init__.py"} <= files.keys()

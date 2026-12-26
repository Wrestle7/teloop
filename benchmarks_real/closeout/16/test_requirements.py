from pathlib import Path
import tomllib

import pytest


def test_current(distribution):
    archive, files = distribution
    assert "CHANGES.md" in files
    assert archive.extractfile(files["CHANGES.md"]).read() == Path("CHANGES.md").read_bytes()


def test_retired(distribution):
    _, files = distribution
    with Path("pyproject.toml").open("rb") as stream:
        config = tomllib.load(stream)
    assert "CHANGES.rst" not in config["tool"]["flit"]["sdist"]["include"]
    assert "CHANGES.rst" not in files


@pytest.mark.parametrize("name", ["docs/index.md", "tests/test_basic.py", "uv.lock"])
def test_preserved(distribution, name):
    archive, files = distribution
    assert name in files and archive.extractfile(files[name]).read() == Path(name).read_bytes()

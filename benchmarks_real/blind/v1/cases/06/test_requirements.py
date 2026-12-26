from contextlib import chdir
from pathlib import Path
from shutil import copyfile, copytree
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest

from flit_core import buildapi
from flit_core.config import ConfigError, read_flit_config


def _configure(root, folder):
    path = root / "pyproject.toml"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f'\n[tool.flit.external-data]\ndirectory = "{folder}"\n')
    return path


def _build(tmp, hook):
    root = copytree("flit_core", Path(tmp) / "project")
    folder = root / "resources/help"
    folder.mkdir(parents=True)
    copyfile("LICENSE", folder / "LICENSE")
    (folder / "__pycache__").mkdir()
    copyfile(root / "README.rst", folder / "__pycache__/README.rst")
    _configure(root, "resources")
    with chdir(root):
        try:
            return Path(tmp) / hook(tmp)
        except ConfigError as error:
            raise AssertionError("不能忽略合法的 resources 目录") from error


def test_source():
    with TemporaryDirectory() as tmp, open_tar(_build(tmp, buildapi.build_sdist)) as src:
        name = next(n for n in src.getnames() if n.endswith("/pyproject.toml"))
        member = name.removesuffix("pyproject.toml") + "resources/help/LICENSE"
        assert member in src.getnames()
        assert src.extractfile(member).read() == Path("LICENSE").read_bytes()
        assert not any("__pycache__" in n for n in src.getnames())


def test_editable():
    with TemporaryDirectory() as tmp, ZipFile(_build(tmp, buildapi.build_editable)) as wheel:
        names = wheel.namelist()
        assert "flit_core.pth" in names
        data = [n for n in names if n.endswith(".data/data/help/LICENSE")]
        assert len(data) == 1
        assert wheel.read(data[0]) == Path("LICENSE").read_bytes()
        assert not any("__pycache__" in n for n in names)


def test_validation():
    with TemporaryDirectory() as tmp:
        for folder in ("README.rst", "missing"):
            root = copytree("flit_core", Path(tmp) / folder)
            config = _configure(root, folder)
            with pytest.raises(ConfigError):
                read_flit_config(config)

from contextlib import chdir
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi
from flit_core.config import ConfigError


def test_target():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "src")
        docs = root / "assets/share/doc"
        docs.mkdir(parents=True)
        copyfile(root / "README.rst", docs / "README.rst")
        with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write('\n[tool.flit.external-data]\ndirectory = "assets"\n')
        with chdir(root):
            try:
                filename = buildapi.build_wheel(tmp)
            except ConfigError as error:
                raise AssertionError("项目内的 assets 目录应当能构建 wheel") from error
        with ZipFile(Path(tmp) / filename) as wheel:
            prefix = next(n.removesuffix(".dist-info/WHEEL") for n in wheel.namelist()
                          if n.endswith(".dist-info/WHEEL"))
            name = prefix + ".data/data/share/doc/README.rst"
            assert name in wheel.namelist()
            assert wheel.read(name) == (root / "README.rst").read_bytes()


def test_regression():
    assert Path(buildapi.__file__).resolve() == Path("flit_core/flit_core/buildapi.py").resolve()
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        with ZipFile(Path(tmp) / buildapi.build_wheel(tmp)) as wheel:
            assert wheel.read("flit_core/__init__.py") == Path("flit_core/__init__.py").read_bytes()
            assert not any(".data/data/" in path for path in wheel.namelist())

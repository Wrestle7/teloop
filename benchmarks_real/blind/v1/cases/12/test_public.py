from contextlib import chdir
from importlib.metadata import distribution, distributions
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi


def test_target():
    vendor = distribution("setuptools").locate_file("setuptools/_vendor")
    pkg = next(d for d in distributions(path=[vendor]) if d.name == "jaraco.functools")
    original = vendor / "jaraco/functools"
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "project"
        module = root / "src/jaraco/functools-stubs"
        module.mkdir(parents=True)
        for name in ("__init__.pyi", "py.typed"):
            copyfile(original / name, module / name)
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "{pkg.name}-stubs"\nversion = "{pkg.version}"\n'
            f'description = "{pkg.metadata["Summary"]}"\n', encoding="utf-8",
        )
        with chdir(root):
            try:
                wheel = buildapi.build_wheel(tmp)
            except ValueError as error:
                raise AssertionError("应能从 src 发现只包含存根的包") from error
        with ZipFile(Path(tmp) / wheel) as archive:
            entry = "jaraco/functools-stubs/__init__.pyi"
            assert entry in archive.namelist()
            assert archive.read(entry) == (original / "__init__.pyi").read_bytes()
            assert "jaraco/functools-stubs/__init__.py" not in archive.namelist()


def test_regression():
    assert Path(buildapi.__file__).resolve() == Path("flit_core/flit_core/buildapi.py").resolve()
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        assert buildapi.get_requires_for_build_wheel() == []
        with ZipFile(Path(tmp) / buildapi.build_wheel(tmp)) as archive:
            assert archive.read("flit_core/__init__.py") == Path("flit_core/__init__.py").read_bytes()

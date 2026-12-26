from contextlib import chdir
from importlib.metadata import distribution, distributions
from pathlib import Path
from shutil import copyfile
from tarfile import open as open_tar
from tempfile import TemporaryDirectory

from flit_core import buildapi


def _project(tmp):
    vendor = distribution("setuptools").locate_file("setuptools/_vendor")
    pkg = next(d for d in distributions(path=[vendor]) if d.name == "jaraco.functools")
    root = Path(tmp) / "source"
    target = root / "src/jaraco_functools-stubs"
    target.mkdir(parents=True)
    for name in ("__init__.pyi", "py.typed"):
        copyfile(vendor / "jaraco/functools" / name, target / name)
    dist = pkg.name.replace(".", "-")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{dist}-stubs"\nversion = "{pkg.version}"\n'
        f'description = "{pkg.metadata["Summary"]}"\ndependencies = ["{pkg.name}=={pkg.version}"]\n',
        encoding="utf-8",
    )
    return root


def test_prepare():
    with TemporaryDirectory() as tmp, chdir(_project(tmp)):
        try:
            assert buildapi.get_requires_for_build_wheel() == []
            assert buildapi.get_requires_for_build_editable() == []
            assert buildapi.get_requires_for_build_sdist() == []
        except (ValueError, FileNotFoundError) as error:
            raise AssertionError("静态元数据应当足以查询构建依赖") from error


def test_archive():
    with TemporaryDirectory() as tmp, chdir(_project(tmp)):
        try:
            path = Path(tmp) / buildapi.build_sdist(tmp)
        except ValueError as error:
            raise AssertionError("存根目录不要求运行时入口") from error
        with open_tar(path) as archive:
            prefix = path.name.removesuffix(".tar.gz")
            for name in ("pyproject.toml", "src/jaraco_functools-stubs/__init__.pyi",
                         "src/jaraco_functools-stubs/py.typed"):
                member = prefix + "/" + name
                assert member in archive.getnames()
                assert archive.extractfile(member).read() == Path(name).read_bytes()

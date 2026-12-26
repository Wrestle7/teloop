from contextlib import chdir
from email.parser import BytesParser
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi, config


def test_target():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "project")
        with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write('\n[project.optional-dependencies]\n"Wheel..Test" = ["pytest"]\n')
        with chdir(root):
            filename = buildapi.build_wheel(tmp)
        with ZipFile(Path(tmp) / filename) as wheel:
            name, = [n for n in wheel.namelist() if n.count("/") == 1 and n.endswith("/METADATA")]
            metadata = BytesParser().parsebytes(wheel.read(name))
            assert metadata.get_all("Provides-Extra") == ["wheel-test"]
            marker, = metadata.get_all("Requires-Dist")
            assert "wheel-test" in marker
            assert "Wheel..Test" not in marker


def test_regression():
    assert Path(config.__file__).resolve() == Path("flit_core/flit_core/config.py").resolve()
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "project")
        path = root / "pyproject.toml"
        with path.open("a", encoding="utf-8") as stream:
            stream.write('\n[project.optional-dependencies]\ntest = ["pytest"]\n')
        assert config.read_flit_config(path).reqs_by_extra == {"test": ["pytest"]}

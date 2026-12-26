from contextlib import chdir
from email.parser import BytesParser
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import __version__, buildapi


def test_target():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "source")
        with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write('\n[tool.flit.module]\nname = "flit_core.vendor.tomli"\n')
        with chdir(root):
            filename = buildapi.build_wheel(tmp)
        with ZipFile(Path(tmp) / filename) as wheel:
            name, = [p for p in wheel.namelist() if p.count("/") == 1 and p.endswith("/METADATA")]
            metadata = BytesParser().parsebytes(wheel.read(name))
            assert metadata.get_all("Import-Name") == ["flit_core.vendor.tomli"]
            assert metadata.get_all("Import-Namespace") == ["flit_core", "flit_core.vendor"]


def test_regression():
    assert Path(buildapi.__file__).resolve() == Path("flit_core/flit_core/buildapi.py").resolve()
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        info = buildapi.prepare_metadata_for_build_wheel(tmp)
        metadata = BytesParser().parsebytes((Path(tmp) / info / "METADATA").read_bytes())
        assert metadata["Name"] == "flit_core"
        assert metadata["Version"] == __version__
        assert metadata.get_all("Import-Name") == ["flit_core"]
        assert "Import-Namespace" not in metadata

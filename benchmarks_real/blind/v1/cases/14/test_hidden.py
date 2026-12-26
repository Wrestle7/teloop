from contextlib import chdir
from email.parser import BytesParser
from importlib.metadata import distribution, distributions
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi


def test_single_namespace_without_a_readme():
    vendor = distribution("setuptools").locate_file("setuptools/_vendor")
    pkg = next(d for d in distributions(path=[vendor]) if d.name == "jaraco.functools")
    with TemporaryDirectory() as tmp, chdir(tmp):
        copytree(vendor / "jaraco/functools", "src/jaraco/functools")
        Path("pyproject.toml").write_text(
            f'[project]\nname = "{pkg.name}"\nversion = "{pkg.version}"\n'
            f'description = "{pkg.metadata["Summary"]}"\n', encoding="utf-8",
        )
        info = buildapi.prepare_metadata_for_build_wheel(tmp)
        meta = BytesParser().parsebytes((Path(info) / "METADATA").read_bytes())
        assert meta.get_all("Import-Name") == [pkg.name]
        assert meta.get_all("Import-Namespace") == ["jaraco"]
        assert meta.get_payload() == ""


def test_editable_retains_distribution_identity():
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        with ZipFile(Path(tmp) / buildapi.build_editable(tmp)) as wheel:
            name, = [p for p in wheel.namelist() if p.endswith(".dist-info/METADATA")]
            data = BytesParser().parsebytes(wheel.read(name))
            assert data["License-Expression"] == "BSD-3-Clause"
            assert "LICENSE" in data.get_all("License-File")
            assert "flit_core.pth" in wheel.namelist()

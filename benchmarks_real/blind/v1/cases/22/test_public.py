from contextlib import chdir
from email.parser import BytesParser
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi
from flit_core.config import ConfigError


def test_target():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "src"
        copytree("flit_core/flit_core", root / "flit_core")
        path = "Distribution License.txt"
        copyfile("flit_core/LICENSE", root / path)
        (root / "pyproject.toml").write_text(
            '[project]\nname = "flit_core"\ndynamic = ["version", "description"]\n'
            f'license-files = ["{path}"]\n', encoding="utf-8",
        )
        with chdir(root):
            try:
                filename = buildapi.build_wheel(tmp)
            except ConfigError as error:
                raise AssertionError("许可证文件名中的空格应原样保留") from error
        with ZipFile(Path(tmp) / filename) as wheel:
            key, = [p for p in wheel.namelist() if p.count("/") == 1 and p.endswith("/METADATA")]
            assert BytesParser().parsebytes(wheel.read(key)).get_all("License-File") == [path]
            member = key.removesuffix("METADATA") + "licenses/" + path
            assert wheel.read(member) == Path("flit_core/LICENSE").read_bytes()


def test_regression():
    assert Path(buildapi.__file__).resolve() == Path("flit_core/flit_core/buildapi.py").resolve()
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        info = buildapi.prepare_metadata_for_build_wheel(tmp)
        metadata = BytesParser().parsebytes((Path(tmp) / info / "METADATA").read_bytes())
        assert "LICENSE" in metadata.get_all("License-File")
        assert metadata["License-Expression"] == "BSD-3-Clause"

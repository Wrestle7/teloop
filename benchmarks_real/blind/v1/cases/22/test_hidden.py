from pathlib import Path
from shutil import copyfile, copytree
from tarfile import open as open_tar
from tempfile import TemporaryDirectory

from flit_core.config import ConfigError
from flit_core.sdist import SdistBuilder


def test_source_tar_keeps_spaces():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "project"
        copytree("flit_core/flit_core", root / "flit_core")
        original = Path("flit_core/LICENSE")
        name = "third party/Flit 许可"
        (root / name).parent.mkdir()
        copyfile(original, root / name)
        config = root / "pyproject.toml"
        config.write_text(
            '[project]\nname = "flit_core"\ndynamic = ["version", "description"]\n'
            'license-files = ["third party/Flit *"]\n', encoding="utf-8",
        )
        try:
            src = SdistBuilder.from_ini_path(config).build(Path(tmp))
        except ConfigError as error:
            raise AssertionError("含空格的子目录应参与源码包匹配") from error
        with open_tar(src) as archive:
            member, = [p for p in archive.getnames() if p.endswith("/" + name)]
            assert archive.extractfile(member).read() == original.read_bytes()


def test_default_license_in_source():
    with TemporaryDirectory() as tmp:
        root = Path("flit_core").resolve()
        src = SdistBuilder.from_ini_path(root / "pyproject.toml").build(Path(tmp))
        with open_tar(src) as archive:
            member, = [p for p in archive.getnames() if p.count("/") == 1 and p.endswith("/LICENSE")]
            assert archive.extractfile(member).read() == (root / "LICENSE").read_bytes()

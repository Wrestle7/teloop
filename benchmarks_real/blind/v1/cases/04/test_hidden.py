import ensurepip
from email.parser import Parser
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from installer.sources import WheelFile


WHEEL = next(Path(ensurepip.__file__).with_name("_bundled").glob("setuptools-*.whl"))


def test_nested_metadata_is_not_the_distribution():
    with TemporaryDirectory() as tmp:
        other = Path(tmp) / WHEEL.name.replace("setuptools-", "SetupTools-")
        copyfile(WHEEL, other)
        with ZipFile(other) as archive:
            paths = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            assert any(n.count("/") > 1 for n in paths)
            top, = [n for n in paths if n.count("/") == 1]
            with WheelFile.open(other) as source:
                assert source.dist_info_dir == top.split("/")[0]
                assert source.read_dist_info("METADATA").encode() == archive.read(top)


def test_original_name():
    with WheelFile.open(WHEEL) as source:
        info = Parser().parsestr(source.read_dist_info("METADATA"))
        assert info["Name"] == "setuptools"
        assert info["Version"] == source.version

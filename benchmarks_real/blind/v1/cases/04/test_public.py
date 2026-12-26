import ensurepip
from email.parser import Parser
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from installer import sources


WHEEL = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))


def test_target():
    with TemporaryDirectory() as tmp:
        renamed = Path(tmp) / WHEEL.name.replace("pip-", "PiP-")
        copyfile(WHEEL, renamed)
        with sources.WheelFile.open(renamed) as source:
            assert source.dist_info_dir == f"pip-{source.version}.dist-info"
            assert "METADATA" in source.dist_info_filenames
            assert Parser().parsestr(source.read_dist_info("METADATA"))["Name"] == "pip"


def test_regression():
    assert Path(sources.__file__).resolve() == Path("src/installer/sources.py").resolve()
    with sources.WheelFile.open(WHEEL) as source:
        assert {"METADATA", "RECORD", "WHEEL"} <= set(source.dist_info_filenames)
        assert Parser().parsestr(source.read_dist_info("WHEEL"))["Root-Is-Purelib"] == "true"

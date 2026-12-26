import ensurepip
import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest

from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import SCHEME_NAMES


BUNDLED = Path(ensurepip.__file__).with_name("_bundled")


def test_install():
    original = next(BUNDLED.glob("pip-*.whl"))
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / original.name.replace("pip-", "PIP-")
        copyfile(original, path)
        schemes = {k: str(Path(tmp) / k) for k in SCHEME_NAMES}
        dest = SchemeDictionaryDestination(schemes, sys.executable, "posix")
        with WheelFile.open(path) as src:
            directory = f"pip-{src.version}.dist-info"
            assert src.dist_info_dir == directory
            src.validate_record()
            install(src, dest, {})
        metadata = Path(schemes["purelib"]) / directory / "METADATA"
        with ZipFile(original) as wheel:
            assert metadata.read_bytes() == wheel.read(directory + "/METADATA")
        assert (metadata.parent / "RECORD").is_file()


def test_identity():
    original = next(BUNDLED.glob("pip-*.whl"))
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / original.name.replace("pip-", "setuptools-")
        copyfile(original, path)
        with WheelFile.open(path) as src, pytest.raises((AssertionError, ValueError)):
            _ = src.dist_info_dir

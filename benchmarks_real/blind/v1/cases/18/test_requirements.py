from base64 import urlsafe_b64encode
import csv
import ensurepip
from hashlib import sha256
from pathlib import Path
from shutil import which
import sys
from tempfile import TemporaryDirectory

import pytest

from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import SCHEME_NAMES


PIP = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))


def _install(tmp, executable, **options):
    schemes = {name: str(Path(tmp) / name) for name in SCHEME_NAMES}
    dest = SchemeDictionaryDestination(schemes, executable, "posix", **options)
    with WheelFile.open(PIP) as src:
        install(src, dest, {})
        return Path(tmp) / "purelib" / src.dist_info_dir / "RECORD"


def test_refresh():
    with TemporaryDirectory() as tmp:
        other = next(p for p in (which("python"), which("python3")) if p and p != sys.executable)
        record = _install(tmp, other)
        script = Path(tmp) / "scripts/pip"
        assert script.read_bytes().startswith(f"#!{other}\n".encode())
        try:
            _install(tmp, sys.executable, overwrite_existing=True)
        except TypeError as error:
            if "overwrite_existing" not in str(error):
                raise
            raise AssertionError("安装目标应能显式启用覆盖") from error
        data = script.read_bytes()
        assert data.startswith(f"#!{sys.executable}\n".encode())
        digest = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
        with record.open(encoding="utf-8", newline="") as fp:
            rows = [row for row in csv.reader(fp) if row[0] == "../scripts/pip"]
        assert rows == [["../scripts/pip", "sha256=" + digest, str(len(data))]]


def test_default():
    with TemporaryDirectory() as tmp:
        record = _install(tmp, sys.executable)
        before = record.read_bytes()
        with pytest.raises(FileExistsError):
            _install(tmp, sys.executable)
        assert record.read_bytes() == before

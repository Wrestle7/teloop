import ensurepip
from pathlib import Path
from shutil import which
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from wheel.wheelfile import WheelFile as WheelWriter

import installer
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import SCHEME_NAMES


ORIGINAL = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))


def _install(wheel, folder):
    paths = {k: str(Path(folder) / k) for k in SCHEME_NAMES}
    dest = SchemeDictionaryDestination(paths, sys.executable, "posix")
    with WheelFile.open(wheel) as src:
        installer.install(src, dest, {})


def test_target():
    with TemporaryDirectory() as tmp:
        source = Path(which("pip"))
        wheel = Path(tmp) / ORIGINAL.name
        expanded = Path(tmp) / "expanded"
        with ZipFile(ORIGINAL) as zf:
            zf.extractall(expanded)
        with WheelWriter(wheel, "w") as writer:
            writer.write_files(str(expanded))
            writer.write(str(source), "pip/tools/pip")
        with ZipFile(wheel) as zf:
            assert (zf.getinfo("pip/tools/pip").external_attr >> 16) & 0o111
        _install(wheel, tmp)
        target = Path(tmp) / "purelib/pip/tools/pip"
        assert target.read_bytes() == source.read_bytes()
        assert target.stat().st_mode & 0o111


def test_regression():
    assert Path(installer.__file__).resolve() == Path("src/installer/__init__.py").resolve()
    with TemporaryDirectory() as tmp:
        _install(ORIGINAL, tmp)
        assert (Path(tmp) / "scripts/pip").stat().st_mode & 0o111
        assert not (Path(tmp) / "purelib/pip/__init__.py").stat().st_mode & 0o111

import ensurepip
from pathlib import Path
from shutil import which
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from wheel.wheelfile import WheelFile as WheelWriter

from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import SCHEME_NAMES


def test_data_tool_outside_site_packages():
    original = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        wheel = root / original.name
        with ZipFile(original) as source, WheelWriter(wheel, "w") as dest:
            for item in source.infolist():
                if item.filename != dest.record_path:
                    dest.writestr(item, source.read(item))
            prefix = dest.dist_info_path.removesuffix(".dist-info")
            dest.write(which("pip"), prefix + ".data/data/libexec/pip")
        paths = {k: str(root / "prefix" / k) for k in SCHEME_NAMES}
        target = SchemeDictionaryDestination(paths, sys.executable, "posix")
        with WheelFile.open(wheel) as src:
            install(src, target, {})
        tool = root / "prefix/data/libexec/pip"
        assert tool.stat().st_mode & 0o100
        assert tool.read_bytes() == Path(which("pip")).read_bytes()


def test_standard_package_metadata():
    original = next(Path(ensurepip.__file__).with_name("_bundled").glob("setuptools-*.whl"))
    with TemporaryDirectory() as tmp, WheelFile.open(original) as src:
        paths = {k: str(Path(tmp) / k) for k in SCHEME_NAMES}
        target = SchemeDictionaryDestination(paths, sys.executable, "posix")
        install(src, target, {})
        info = Path(tmp) / "purelib" / src.dist_info_dir
        assert (info / "METADATA").read_bytes() == src.read_dist_info("METADATA").encode()
        assert not (info / "WHEEL").stat().st_mode & 0o111

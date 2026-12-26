import csv
import ensurepip
from pathlib import Path
from shutil import copyfile, which
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from wheel.wheelfile import WheelFile as WheelWriter

from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.sources import WheelFile
from installer.utils import SCHEME_NAMES


def _stage(root):
    original = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))
    output = root / original.name
    with WheelFile.open(original) as source:
        data = source.data_dir
        info = source.dist_info_dir
    with ZipFile(original) as archive:
        archive.extractall(root / "expanded")
    # Windows 挂载会把普通文件显示为 0777，在 Linux 临时盘上按普通资源重新创建。
    plain = root / "LICENSE"
    copyfile("LICENSE", plain)
    assert not plain.stat().st_mode & 0o111
    with WheelWriter(output, "w") as writer:
        writer.write_files(str(root / "expanded"))
        writer.write(which("pip3"), data + "/scripts/pip-bootstrap")
        writer.write(str(plain), data + "/data/share/installer/LICENSE")
    with ZipFile(output) as archive:
        assert not (archive.getinfo(data + "/data/share/installer/LICENSE").external_attr >> 16) & 0o111
        assert (archive.getinfo(data + "/scripts/pip-bootstrap").external_attr >> 16) & 0o111
    dest = SchemeDictionaryDestination({k: str(root / k) for k in SCHEME_NAMES}, sys.executable, "posix")
    with WheelFile.open(output) as source:
        install(source, dest, {})
    return root / "purelib" / info / "RECORD"


def test_scripts():
    with TemporaryDirectory() as tmp:
        record = _stage(Path(tmp))
        script = Path(tmp) / "scripts/pip-bootstrap"
        assert script.read_bytes() == Path(which("pip3")).read_bytes()
        assert script.stat().st_mode & 0o111
        with record.open(encoding="utf-8", newline="") as stream:
            row, = [r for r in csv.reader(stream) if r[0] == "../scripts/pip-bootstrap"]
        assert (record.parent.parent / row[0]).samefile(script)
        assert int(row[2]) == script.stat().st_size


def test_plain():
    with TemporaryDirectory() as tmp:
        record = _stage(Path(tmp))
        license_file = Path(tmp) / "data/share/installer/LICENSE"
        assert license_file.read_bytes() == Path("LICENSE").read_bytes()
        assert not license_file.stat().st_mode & 0o111
        assert not record.stat().st_mode & 0o111

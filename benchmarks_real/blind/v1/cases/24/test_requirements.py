import csv
import ensurepip
from io import StringIO
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from installer.records import parse_record_file
from installer.sources import WheelFile


ORIGINAL = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))


def _inventory():
    with WheelFile.open(ORIGINAL) as src:
        rows = csv.reader(StringIO(src.read_dist_info("RECORD"), newline=""))
        return [tuple(row) for row in rows]


def test_mixed():
    original = [row for row in _inventory() if row[0].count("/") > 1]
    stream = StringIO(newline="")
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
    for name, digest, size in original:
        path = PurePosixPath(name)
        writer.writerow([f"{PureWindowsPath(path.parent)}/{path.name}", digest, size])
    stream.seek(0)
    assert original
    assert list(parse_record_file(stream)) == original


def test_contents():
    rows = _inventory()
    stream = StringIO(newline="")
    csv.writer(stream).writerows((PureWindowsPath(path), digest, size) for path, digest, size in rows)
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / ORIGINAL.name
        with ZipFile(ORIGINAL) as wheel, ZipFile(path, "w") as converted:
            for entry in wheel.infolist():
                data = stream.getvalue().encode() if entry.filename.endswith("/RECORD") else wheel.read(entry)
                converted.writestr(entry, data)
        with WheelFile.open(path) as src:
            actual = {r[0]: r[1:] for r, _, _ in src.get_contents()}
            assert actual[f"{src.dist_info_dir}/RECORD"] == ("", "")
            assert actual == {name: (digest, size) for name, digest, size in rows}

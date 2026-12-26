import csv
import ensurepip
from io import StringIO, TextIOWrapper
from pathlib import Path, PureWindowsPath
from zipfile import ZipFile

from installer import records


def _original():
    path = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))
    with ZipFile(path) as wheel:
        name, = [n for n in wheel.namelist() if n.endswith(".dist-info/RECORD")]
        with TextIOWrapper(wheel.open(name), encoding="utf-8", newline="") as stream:
            return [tuple(row) for row in csv.reader(stream)]


def test_target():
    original = _original()
    stream = StringIO(newline="")
    csv.writer(stream).writerows((PureWindowsPath(path), digest, size) for path, digest, size in original)
    stream.seek(0)
    rows = list(records.parse_record_file(stream))
    assert [r for r in rows if r[0] == "pip/__init__.py"] == [r for r in original if r[0] == "pip/__init__.py"]
    assert rows == original


def test_regression():
    assert Path(records.__file__).resolve() == Path("src/installer/records.py").resolve()
    original = _original()
    stream = StringIO(newline="")
    csv.writer(stream).writerows(original)
    stream.seek(0)
    assert list(records.parse_record_file(stream)) == original

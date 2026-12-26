import csv
import ensurepip
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

from installer import utils
from installer.records import RecordEntry


def _records():
    wheel = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))
    with ZipFile(wheel) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".dist-info/RECORD"))
        with TextIOWrapper(archive.open(name), encoding="utf-8", newline="") as stream:
            return list(csv.reader(stream))


def _round_trip(rows):
    entries = (("purelib", RecordEntry.from_elements(*row)) for row in rows)
    with TextIOWrapper(utils.construct_record_file(entries), encoding="utf-8", newline="") as fp:
        return list(csv.reader(fp))


def test_target():
    rows = _records()
    assert _round_trip(reversed(rows)) == sorted(rows, key=lambda row: row[0])


def test_regression():
    assert Path(utils.__file__).resolve() == Path("src/installer/utils.py").resolve()
    rows = sorted(_records(), key=lambda row: row[0])
    assert any(r[0].endswith("/RECORD") and r[1:] == ["", ""] for r in rows)
    assert _round_trip(rows) == rows

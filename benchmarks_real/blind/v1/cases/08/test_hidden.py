import csv
import ensurepip
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

from installer.records import RecordEntry
from installer.utils import construct_record_file


def _entries():
    path = next(Path(ensurepip.__file__).with_name("_bundled").glob("setuptools-*.whl"))
    with ZipFile(path) as wheel:
        name = next(n for n in wheel.namelist() if n.count("/") == 1 and n.endswith("/RECORD"))
        with TextIOWrapper(wheel.open(name), encoding="utf-8", newline="") as source:
            return [RecordEntry.from_elements(*r) for r in csv.reader(source)]


def test_interleaved():
    entries = _entries()
    ordered = entries[1::2] + entries[::2]
    stream = construct_record_file(("purelib", r) for r in ordered)
    with TextIOWrapper(stream, encoding="utf-8", newline="") as reader:
        rows = list(csv.reader(reader))
    expected = [list(r.to_row()) for r in sorted(entries, key=lambda r: r.path)]
    assert rows == expected


def test_metadata_only():
    entry, = [r for r in _entries() if r.path.count("/") == 1 and r.path.endswith("/RECORD")]
    with construct_record_file([("purelib", entry)]) as stream:
        assert stream.read() == (entry.path + ",,\n").encode()

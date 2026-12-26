import csv
from base64 import urlsafe_b64encode
from contextlib import chdir
from hashlib import sha256
from io import TextIOWrapper
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi


def _verify(build, resource, prefix):
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "src")
        original = root / "LICENSE"
        copyfile(original, root / resource)
        with chdir(root):
            filename = build(tmp)
        with ZipFile(Path(tmp) / filename) as wheel:
            record = next(n for n in wheel.namelist() if n.endswith(".dist-info/RECORD"))
            expected = prefix.format(info=record.removesuffix("/RECORD")) + resource
            assert wheel.read(expected) == original.read_bytes()
            with TextIOWrapper(wheel.open(record), encoding="utf-8", newline="") as stream:
                rows = list(csv.reader(stream))
            assert rows.count([record, "", ""]) == 1
            assert sorted(row[0] for row in rows) == sorted(wheel.namelist())
            for row in rows:
                if row[0] != record:
                    data = wheel.read(row[0])
                    digest = urlsafe_b64encode(sha256(data).digest()).decode("ascii").rstrip("=")
                    assert row[1:] == ["sha256=" + digest, str(len(data))]


def test_paths():
    _verify(buildapi.build_wheel, 'flit_core/许可,"原件".txt', "")


def test_editable():
    _verify(buildapi.build_editable, "LICENSE,copy", "{info}/licenses/")

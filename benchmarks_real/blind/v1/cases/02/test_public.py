import csv
from contextlib import chdir
from io import TextIOWrapper
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import buildapi


def _record(wheel):
    name = next(n for n in wheel.namelist() if n.endswith(".dist-info/RECORD"))
    with TextIOWrapper(wheel.open(name), encoding="utf-8", newline="") as stream:
        return name, list(csv.reader(stream))


def test_target():
    with TemporaryDirectory() as tmp:
        project = copytree("flit_core", Path(tmp) / "project")
        path = "flit_core/README,original.rst"
        copyfile(project / "README.rst", project / path)
        with chdir(project):
            filename = buildapi.build_wheel(tmp)
        with ZipFile(Path(tmp) / filename) as wheel:
            _, rows = _record(wheel)
            assert wheel.read(path) == (project / "README.rst").read_bytes()
            assert [row[0] for row in rows].count(path) == 1
            assert all(len(row) == 3 for row in rows)


def test_regression():
    assert Path(buildapi.__file__).resolve() == Path("flit_core/flit_core/buildapi.py").resolve()
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        with ZipFile(Path(tmp) / buildapi.build_wheel(tmp)) as wheel:
            name, rows = _record(wheel)
            assert rows.count([name, "", ""]) == 1
            assert sorted(row[0] for row in rows) == sorted(wheel.namelist())
            assert wheel.read("flit_core/common.py") == Path("flit_core/common.py").read_bytes()

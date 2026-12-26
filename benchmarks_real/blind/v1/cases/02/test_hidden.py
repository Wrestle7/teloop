import csv
from io import StringIO
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core.wheel import make_wheel_in


def _inventory(root, output):
    artifact = make_wheel_in(root / "pyproject.toml", output)
    with ZipFile(artifact.file) as archive:
        record = next(p for p in archive.namelist() if p.endswith(".dist-info/RECORD"))
        rows = csv.reader(StringIO(archive.read(record).decode("utf-8"), newline=""))
        return list(rows), archive.namelist()


def test_directory_names():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "source")
        folder = root / "flit_core/资料,旧版"
        folder.mkdir()
        target = folder / '详细"说明".rst'
        copyfile(root / "README.rst", target)
        rows, members = _inventory(root, Path(tmp))
        path = target.relative_to(root).as_posix()
        assert path in members
        size = str(target.stat().st_size)
        assert [row[0] for row in rows if len(row) == 3 and row[2] == size].count(path) == 1


def test_unquoted_members():
    with TemporaryDirectory() as tmp:
        rows, members = _inventory(Path("flit_core").resolve(), Path(tmp))
        assert any(n.endswith(".dist-info/licenses/LICENSE") for n in members)
        assert sorted(r[0] for r in rows if len(r) == 3) == sorted(members)

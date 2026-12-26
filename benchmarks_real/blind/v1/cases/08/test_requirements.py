import csv
import ensurepip
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from installer import install
from installer.destinations import SchemeDictionaryDestination
from installer.records import RecordEntry, parse_record_file
from installer.sources import WheelFile
from installer.utils import SCHEME_NAMES, construct_record_file


PIP = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))


def test_reproducible():
    with WheelFile.open(PIP) as src:
        records = parse_record_file(src.read_dist_info("RECORD").splitlines())
        items = [("purelib", RecordEntry.from_elements(*row)) for row in records]
    with construct_record_file(iter(items)) as first, construct_record_file(reversed(items)) as second:
        assert first.read() == second.read()


def test_installed():
    with TemporaryDirectory() as tmp:
        schemes = {k: str(Path(tmp) / k) for k in SCHEME_NAMES}
        dest = SchemeDictionaryDestination(schemes, sys.executable, "posix")
        with WheelFile.open(PIP) as src:
            install(src, dest, {})
            site = Path(schemes["purelib"])
            path = site / src.dist_info_dir / "RECORD"
        with path.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream))
        paths = [p for p, _, _ in rows]
        assert "../scripts/pip" in paths
        assert all((site / p).is_file() for p in paths)
        relative = [p.removeprefix("../scripts/") for p in paths]
        assert relative == sorted(relative)

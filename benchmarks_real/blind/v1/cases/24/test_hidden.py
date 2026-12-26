import csv
import ensurepip
from io import StringIO
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from installer.sources import WheelFile


ORIGINAL = next(Path(ensurepip.__file__).with_name("_bundled").glob("setuptools-*.whl"))


def test_validation_of_nested_entries():
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / ORIGINAL.name
        with ZipFile(ORIGINAL) as wheel, ZipFile(path, "w") as adjusted:
            for item in wheel.infolist():
                data = wheel.read(item)
                if item.filename.count("/") == 1 and item.filename.endswith("/RECORD"):
                    rows = csv.reader(StringIO(data.decode(), newline=""))
                    out = StringIO(newline="")
                    writer = csv.writer(out)
                    for name, digest, size in rows:
                        rel = PureWindowsPath(name) if name.startswith("setuptools/_vendor/") else name
                        writer.writerow([rel, digest, size])
                    data = out.getvalue().encode()
                adjusted.writestr(item, data)
        with WheelFile.open(path) as src:
            try:
                src.validate_record()
            except src.validation_error as error:
                raise AssertionError("归档中的内嵌依赖与 Windows 清单应能逐项对应") from error


def test_original_whole_wheel():
    with WheelFile.open(ORIGINAL) as src:
        src.validate_record()
        assert "WHEEL" in src.dist_info_filenames
        assert "METADATA" in src.dist_info_filenames

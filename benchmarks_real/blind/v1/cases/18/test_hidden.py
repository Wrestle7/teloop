import ensurepip
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pytest

from installer.__main__ import _main


WHEEL = next(Path(ensurepip.__file__).with_name("_bundled").glob("setuptools-*.whl"))


def test_reinstall_under_destdir():
    with TemporaryDirectory() as tmp:
        args = ["--no-compile-bytecode", "-d", tmp, "-p", "/opt/tools", str(WHEEL)]
        _main(args)
        site, = (Path(tmp) / "opt/tools").glob("lib/python*/site-packages")
        try:
            _main(["--overwrite-existing", *args])
        except SystemExit as error:
            raise AssertionError("暂存安装也应接受显式覆盖") from error
        with ZipFile(WHEEL) as original:
            path = "setuptools/__init__.py"
            assert (site / path).read_bytes() == original.read(path)
        record, = site.glob("setuptools-*.dist-info/RECORD")
        assert record.stat().st_size > 0


def test_default_staging_conflict():
    with TemporaryDirectory() as tmp:
        args = ["--no-compile-bytecode", "--destdir", tmp, str(WHEEL)]
        _main(args)
        with pytest.raises(FileExistsError):
            _main(args)

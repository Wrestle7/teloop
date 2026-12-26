import ensurepip
from email.parser import BytesParser
from pathlib import Path
from tempfile import TemporaryDirectory

from installer.__main__ import _main


BUNDLE = Path(ensurepip.__file__).with_name("_bundled")


def test_reverse_order_in_staging_root():
    wheels = [str(next(BUNDLE.glob(name + "-*.whl"))) for name in ("setuptools", "pip")]
    with TemporaryDirectory() as tmp:
        args = ["-d", tmp, "-p", "/opt/tools", "--no-compile-bytecode", "--validate-record", "entries"]
        try:
            _main(args + wheels)
        except SystemExit as error:
            raise AssertionError("批量安装应接受两个位置参数") from error
        root = Path(tmp) / "opt/tools"
        site, = root.glob("lib/python*/site-packages")
        names = {BytesParser().parsebytes(p.read_bytes())["Name"] for p in site.glob("*.dist-info/METADATA")}
        assert names == {"pip", "setuptools"}
        assert (root / "bin/pip").read_bytes().startswith(b"#!")
        assert not list(root.rglob("*.pyc"))


def test_single_package_staging():
    with TemporaryDirectory() as tmp:
        _main(["-d", tmp, "--no-compile-bytecode", str(next(BUNDLE.glob("setuptools-*.whl")))])
        assert list(Path(tmp).rglob("setuptools-*.dist-info/METADATA"))
        assert not list(Path(tmp).rglob("pip-*.dist-info/METADATA"))

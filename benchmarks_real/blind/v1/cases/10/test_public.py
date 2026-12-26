import ensurepip
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from installer import __main__


BUNDLE = Path(ensurepip.__file__).with_name("_bundled")


def _install(folder, *wheels):
    return subprocess.run(
        [sys.executable, "-m", "installer", "--prefix", folder, "--no-compile-bytecode", *wheels],
        cwd="src", capture_output=True, text=True, timeout=30,
    )


def test_target():
    pip = next(BUNDLE.glob("pip-*.whl"))
    tools = next(BUNDLE.glob("setuptools-*.whl"))
    with TemporaryDirectory() as tmp:
        result = _install(tmp, pip, tools)
        assert result.returncode == 0, result.stderr
        for path, name in [(pip, "pip"), (tools, "setuptools")]:
            init, = Path(tmp).glob(f"lib/python*/site-packages/{name}/__init__.py")
            with ZipFile(path) as wheel:
                assert init.read_bytes() == wheel.read(f"{name}/__init__.py")
        assert not list(Path(tmp).rglob("*.pyc"))


def test_regression():
    assert Path(__main__.__file__).resolve() == Path("src/installer/__main__.py").resolve()
    with TemporaryDirectory() as tmp:
        result = _install(tmp, next(BUNDLE.glob("pip-*.whl")))
        assert result.returncode == 0, result.stderr
        assert (Path(tmp) / "bin/pip").is_file()
        assert list(Path(tmp).rglob("pip-*.dist-info/RECORD"))

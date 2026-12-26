import ensurepip
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from installer import __main__


WHEEL = next(Path(ensurepip.__file__).with_name("_bundled").glob("pip-*.whl"))


def _run(prefix, *options):
    return subprocess.run(
        [sys.executable, "-m", "installer", "--prefix", prefix,
         "--no-compile-bytecode", *options, WHEEL],
        cwd="src", capture_output=True, text=True, timeout=30,
    )


def test_target():
    with TemporaryDirectory() as tmp:
        assert _run(tmp).returncode == 0
        script = Path(tmp) / "bin/pip"
        installed = script.read_bytes()
        result = _run(tmp, "--overwrite-existing")
        assert result.returncode == 0, result.stderr
        assert script.read_bytes() == installed
        assert list(Path(tmp).rglob("pip-*.dist-info/RECORD"))


def test_regression():
    assert Path(__main__.__file__).resolve() == Path("src/installer/__main__.py").resolve()
    with TemporaryDirectory() as tmp:
        assert _run(tmp).returncode == 0
        before = (Path(tmp) / "bin/pip").read_bytes()
        result = _run(tmp)
        assert result.returncode != 0
        assert "FileExistsError" in result.stderr
        assert (Path(tmp) / "bin/pip").read_bytes() == before

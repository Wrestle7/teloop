import csv
import ensurepip
from importlib.metadata import distributions
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


BUNDLE = Path(ensurepip.__file__).with_name("_bundled")
WHEELS = (next(BUNDLE.glob("pip-*.whl")), next(BUNDLE.glob("setuptools-*.whl")))


def _run(prefix, *arguments):
    return subprocess.run(
        [sys.executable, "-m", "installer", "-p", prefix, *arguments],
        cwd="src", capture_output=True, text=True, timeout=45,
    )


def test_records():
    with TemporaryDirectory() as tmp:
        result = _run(tmp, "--validate-record", "all", "--no-compile-bytecode", *WHEELS)
        assert result.returncode == 0, result.stderr
        site, = Path(tmp).glob("lib/python*/site-packages")
        projects = {d.name: d for d in distributions(path=[site])}
        assert set(projects) == {"pip", "setuptools"}
        for name, dist in projects.items():
            record = site / f"{name}-{dist.version}.dist-info/RECORD"
            with record.open(encoding="utf-8", newline="") as stream:
                paths = [row[0] for row in csv.reader(stream)]
            assert f"{name}/__init__.py" in paths
            assert all((site / p).is_file() for p in paths)
            for ep in dist.entry_points.select(group="console_scripts"):
                assert (Path(tmp) / "bin" / ep.name).is_file()


def test_options():
    with TemporaryDirectory() as tmp:
        assert _run(tmp).returncode == 2
        result = _run(tmp, "--compile-bytecode", "2", *WHEELS)
        assert result.returncode == 0, result.stderr
        site, = Path(tmp).glob("lib/python*/site-packages")
        for name in ("pip", "setuptools"):
            cache, = (site / name / "__pycache__").glob("__init__.*.pyc")
            assert cache.name.endswith(".opt-2.pyc")

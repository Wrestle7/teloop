from contextlib import chdir
from email.parser import BytesParser
from pathlib import Path
from shutil import copytree
from tarfile import open as open_tar
from tempfile import TemporaryDirectory

from flit_core import buildapi


def test_description():
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        info = buildapi.prepare_metadata_for_build_editable(tmp)
        data = (Path(tmp) / info / "METADATA").read_bytes()
        headers = BytesParser().parsebytes(data)
        assert headers.defects == []
        assert headers.get_payload(decode=True).rstrip(b"\n") == Path("README.rst").read_bytes().rstrip(b"\n")


def test_namespaces():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "project")
        with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write('\n[tool.flit.module]\nname = "flit_core.vendor.tomli"\n')
        with chdir(root):
            filename = buildapi.build_sdist(tmp)
        with open_tar(Path(tmp) / filename) as src:
            key, = [p for p in src.getnames() if p.endswith("/PKG-INFO")]
            msg = BytesParser().parse(src.extractfile(key))
            assert msg.get_all("Import-Name") == ["flit_core.vendor.tomli"]
            assert msg.get_all("Import-Namespace") == ["flit_core", "flit_core.vendor"]
            assert msg.defects == []

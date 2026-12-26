from contextlib import chdir
from email.parser import BytesParser
import ensurepip
from pathlib import Path
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core import __version__, buildapi


def test_top_level_stubs():
    bundled = Path(ensurepip.__file__).with_name("_bundled")
    with ZipFile(next(bundled.glob("setuptools-*.whl"))) as wheel:
        key = next(n for n in wheel.namelist() if "/jaraco.functools-" in n and n.endswith("/METADATA"))
        metadata = BytesParser().parsebytes(wheel.read(key))
        data = wheel.read("setuptools/_vendor/jaraco/functools/__init__.pyi")
    with TemporaryDirectory() as tmp, chdir(tmp):
        name = metadata["Name"].replace(".", "_") + "-stubs"
        folder = Path(name)
        folder.mkdir()
        (folder / "__init__.pyi").write_bytes(data)
        Path("pyproject.toml").write_text(
            f'[project]\nname = "{name}"\nversion = "{metadata["Version"]}"\n'
            f'description = "{metadata["Summary"]}"\n', encoding="utf-8",
        )
        try:
            assert buildapi.get_requires_for_build_sdist() == []
            whl = buildapi.build_wheel(tmp)
        except ValueError as error:
            raise AssertionError("根目录布局也应发现存根包") from error
        with ZipFile(whl) as built:
            assert built.read(f"{name}/__init__.pyi") == data
        with open_tar(buildapi.build_sdist(tmp)) as src:
            paths = [p for p in src.getnames() if p.endswith(f"/{name}/__init__.pyi")]
            assert len(paths) == 1
            assert src.extractfile(paths[0]).read() == data


def test_dynamic_metadata():
    with TemporaryDirectory() as tmp, chdir("flit_core"):
        info = buildapi.prepare_metadata_for_build_wheel(tmp)
        headers = BytesParser().parsebytes((Path(tmp) / info / "METADATA").read_bytes())
        assert headers["Name"] == "flit_core"
        assert headers["Version"] == __version__

from pathlib import Path
from shutil import copyfile, copytree
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from flit_core.config import ConfigError
from flit_core.sdist import SdistBuilder
from flit_core.wheel import make_wheel_in


def test_sibling_resources_with_the_same_name():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "source")
        files = {"手册/版权": Path("LICENSE"), "包/版权": root / "flit_core/vendor/tomli-1.2.3.dist-info/LICENSE"}
        for rel, original in files.items():
            target = root / "release/docs" / rel
            target.parent.mkdir(parents=True)
            copyfile(original, target)
        config = root / "pyproject.toml"
        with config.open("a", encoding="utf-8") as stream:
            stream.write('\n[tool.flit.external-data]\ndirectory = "release/docs"\n')
        try:
            artifact = make_wheel_in(config, Path(tmp))
        except ConfigError as error:
            raise AssertionError("嵌套数据目录应相对于配置文件解析") from error
        with ZipFile(artifact.file) as wheel:
            for rel, original in files.items():
                results = [p for p in wheel.namelist() if p.endswith(".data/data/" + rel)]
                assert len(results) == 1
                assert wheel.read(results[0]) == original.read_bytes()
        with open_tar(SdistBuilder.from_ini_path(config).build(Path(tmp))) as src:
            for rel, original in files.items():
                results = [p for p in src.getnames() if p.endswith("/release/docs/" + rel)]
                assert len(results) == 1
                assert src.extractfile(results[0]).read() == original.read_bytes()


def test_module_source_is_preserved():
    with TemporaryDirectory() as tmp:
        root = Path("flit_core").resolve()
        builder = SdistBuilder.from_ini_path(root / "pyproject.toml")
        with open_tar(builder.build(Path(tmp))) as src:
            path, = [p for p in src.getnames() if p.endswith("/flit_core/versionno.py")]
            assert src.extractfile(path).read() == (root / "flit_core/versionno.py").read_bytes()

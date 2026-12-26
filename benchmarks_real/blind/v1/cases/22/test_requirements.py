from contextlib import chdir
from email.parser import BytesParser
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import TemporaryDirectory
import tomllib

import pytest

from flit_core import buildapi
from flit_core.config import ConfigError, prep_toml_config


def test_patterns():
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "package"
        copytree("flit_core/flit_core", root / "flit_core")
        folder = root / "Legal Copies"
        folder.mkdir()
        copyfile("flit_core/LICENSE", folder / "LICENSE flit.txt")
        copyfile("flit_core/flit_core/vendor/tomli-1.2.3.dist-info/LICENSE", folder / "LICENSE tomli.txt")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "flit_core"\ndynamic = ["version", "description"]\n'
            'license-files = ["Legal Copies/LICENSE *.txt", "Legal Copies/LICENSE flit.txt"]\n',
            encoding="utf-8",
        )
        with chdir(root):
            try:
                info = buildapi.prepare_metadata_for_build_wheel(tmp)
            except ConfigError as error:
                raise AssertionError("合法的带空格通配符应当匹配两个许可证") from error
        headers = BytesParser().parsebytes((Path(tmp) / info / "METADATA").read_bytes())
        assert sorted(headers.get_all("License-File")) == [
            "Legal Copies/LICENSE flit.txt", "Legal Copies/LICENSE tomli.txt",
        ]


def test_errors():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "src")
        path = root / "pyproject.toml"
        copyfile(root / "LICENSE", root / "LICENSE|copy")
        for pattern in ("No Such License*.txt", "LICENSE|copy"):
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            data["project"]["license-files"] = [pattern]
            with pytest.raises(ConfigError):
                prep_toml_config(data, path)

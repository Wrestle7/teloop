from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import tomllib

import pytest

from flit_core.config import ConfigError, read_flit_config


def _legacy(root, extra):
    source = Path("flit_core/pyproject.toml")
    project = tomllib.loads(source.read_text(encoding="utf-8"))["project"]
    module = project["name"]
    copytree(source.parent / module, root / module)
    config = root / "pyproject.toml"
    config.write_text(
        f'[tool.flit.metadata]\nmodule = "{module}"\nauthor = "{project["authors"][0]["name"]}"\n'
        f'[tool.flit.metadata.requires-extra]\n{extra}\n',
        encoding="utf-8",
    )
    return config


def test_legacy_collision():
    with TemporaryDirectory() as tmp:
        config = _legacy(Path(tmp), '"Test.Tools" = ["pytest"]\ntest__tools = ["wheel"]')
        with pytest.raises(ConfigError):
            read_flit_config(config)


def test_unchanged_legacy_key():
    with TemporaryDirectory() as tmp:
        config = _legacy(Path(tmp), 'build = ["wheel"]')
        parsed = read_flit_config(config)
        assert parsed.reqs_by_extra["build"] == ["wheel"]
        assert parsed.metadata["provides_extra"] == ["build"]

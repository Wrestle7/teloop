from contextlib import chdir
from email.parser import BytesParser
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import tomllib

from packaging.requirements import Requirement
import pytest

from flit_core import buildapi
from flit_core.config import ConfigError, prep_toml_config


CONFIG = Path("flit_core/pyproject.toml")


def test_markers():
    with TemporaryDirectory() as tmp:
        root = copytree("flit_core", Path(tmp) / "project")
        with (root / "pyproject.toml").open("a", encoding="utf-8") as stream:
            stream.write(
                "\n[project.optional-dependencies]\n"
                '''"Wheel_-.Build" = ['wheel; python_version >= "3.8"']\n'''
            )
        with chdir(root):
            info = buildapi.prepare_metadata_for_build_wheel(tmp)
        msg = BytesParser().parsebytes((Path(tmp) / info / "METADATA").read_bytes())
        assert msg.get_all("Provides-Extra") == ["wheel-build"]
        raw, = msg.get_all("Requires-Dist")
        assert "wheel-build" in raw
        req = Requirement(raw)
        assert req.name == "wheel"
        assert req.marker.evaluate({"extra": "wheel-build", "python_version": "3.11"})
        assert not req.marker.evaluate({"extra": "wheel-build", "python_version": "3.7"})
        assert not req.marker.evaluate({"extra": "", "python_version": "3.11"})


def test_reject():
    for groups in ({"Py_Test": ["pytest"], "py-test": ["wheel"]}, {"-test": ["pytest"]}):
        data = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
        data["project"]["optional-dependencies"] = groups
        with pytest.raises(ConfigError):
            prep_toml_config(data, CONFIG)


def test_old():
    project = tomllib.loads(CONFIG.read_text(encoding="utf-8"))["project"]
    metadata = {
        "module": project["name"], "author": project["authors"][0]["name"],
        "requires": ["packaging"], "requires-extra": {"Py_Test": ["pytest"]},
    }
    cfg = prep_toml_config({"tool": {"flit": {"metadata": metadata}}}, CONFIG)
    assert cfg.reqs_by_extra[".none"] == ["packaging"]
    assert cfg.reqs_by_extra.get("py-test") == ["pytest"]
    assert cfg.metadata["provides_extra"] == ["py-test"]

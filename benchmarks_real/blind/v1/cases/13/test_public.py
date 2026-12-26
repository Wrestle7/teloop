from pathlib import Path

import pytest
import tomlkit


def test_target():
    with pytest.raises(ValueError):
        tomlkit.comment("section\x0bindex")


def test_regression():
    assert Path(tomlkit.__file__).resolve() == Path.cwd() / "tomlkit" / "__init__.py"
    doc = tomlkit.document()
    doc.add(tomlkit.comment("第一行\n第二行\t已完成"))
    doc["done"] = True
    assert tomlkit.dumps(doc) == "# 第一行\n# 第二行\t已完成\ndone = true\n"

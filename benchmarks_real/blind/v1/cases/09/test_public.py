from pathlib import Path

import tomlkit


def test_target():
    config = tomlkit.parse("pattern = '\\d+'\n")
    config["pattern"] = r"\w+"
    assert tomlkit.dumps(config) == "pattern = '\\w+'\n"


def test_regression():
    assert Path(tomlkit.__file__).resolve() == Path.cwd() / "tomlkit" / "__init__.py"
    config = tomlkit.parse('name = "old"\n')
    config["name"] = "new"
    config["label"] = "标签"
    assert tomlkit.dumps(config) == 'name = "new"\nlabel = "标签"\n'

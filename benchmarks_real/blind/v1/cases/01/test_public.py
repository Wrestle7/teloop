from pathlib import Path

import tomlkit


def test_target():
    config = tomlkit.parse("ports = [9000, 443, 8080]\n")
    ports = config["ports"]
    assert ports.sort() is None
    assert ports == [443, 8080, 9000]
    assert tomlkit.dumps(config) == "ports = [443, 8080, 9000]\n"


def test_regression():
    assert Path(tomlkit.__file__).resolve() == Path.cwd() / "tomlkit" / "__init__.py"
    values = tomlkit.value("[2, 5, 8]")
    values[-1] = 9
    assert values.as_string() == "[2, 5, 9]"

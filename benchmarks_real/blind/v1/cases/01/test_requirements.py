import tomllib

import tomlkit


def test_layout():
    source = "weights = [\n  90,  # low\n  15,  # high\n]\n"
    config = tomlkit.loads(source)
    config["weights"].sort()
    assert tomlkit.dumps(config) == "weights = [\n  15,  # low\n  90,  # high\n]\n"


def test_ordering():
    words = tomlkit.item(["log", "output", "err", "src", "inputs"])
    assert words.sort(key=len, reverse=True) is None
    expected = ["output", "inputs", "log", "err", "src"]
    assert list(words) == expected
    assert tomllib.loads("files = " + words.as_string())["files"] == expected

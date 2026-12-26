import pytest
import tomlkit


def test_item():
    doc = tomlkit.parse("port = 8080 # local\n")
    for invalid in ("bad\x7f", "two\nlines", "a\rb"):
        with pytest.raises(ValueError):
            doc["port"].comment(invalid)
        assert tomlkit.dumps(doc) == "port = 8080 # local\n"
    doc["port"].comment("app\tport")
    assert tomlkit.dumps(doc) == "port = 8080 # app\tport\n"


def test_array():
    values = tomlkit.array("[8, 13]")
    for invalid in ("new\x00row", "line\r\nbreak"):
        with pytest.raises(ValueError):
            values.add_line(21, comment=invalid)
        assert values.as_string() == "[8, 13]"
        assert list(values) == [8, 13]

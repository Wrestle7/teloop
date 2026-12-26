import tomllib
from io import StringIO

import tomlkit


def test_reorder_then_edit():
    config = tomlkit.load(StringIO("[worker]\npriority = [5, -9, 4, -4, 2,]\n"))
    values = config["worker"]["priority"]
    values.sort(key=abs)
    assert values.unwrap() == [2, 4, -4, 5, -9]
    values[2] = -8
    output = StringIO()
    tomlkit.dump(config, output)
    assert tomllib.loads(output.getvalue()) == {"worker": {"priority": [2, 4, -8, 5, -9]}}
    assert output.getvalue().endswith("[2, 4, -8, 5, -9,]\n")


def test_already_in_order():
    for literal in ("[]", "[42]", "[  7, 7, 3 ]"):
        values = tomlkit.value(literal)
        assert values.sort(reverse=True) is None
        assert values.as_string() == literal

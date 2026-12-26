import tomllib

import pytest
import tomlkit


def test_disallowed_characters():
    for code in (*range(9), *range(11, 32), 127):
        with pytest.raises(ValueError):
            tomlkit.comment(f"start\r\nbody{chr(code)}end")
        with pytest.raises(ValueError):
            tomlkit.string("safe").comment(f"left{chr(code)}right")


def test_comments_remain_parseable():
    doc = tomlkit.document()
    doc.add(tomlkit.comment("batch\r\ncount = 999"))
    samples = tomlkit.array()
    samples.add_line(3, 5, comment="两个\t样本")
    doc["values"] = samples
    result = tomlkit.dumps(doc)
    assert "# batch\r\n# count = 999" in result
    assert "# 两个\t样本" in result
    assert tomllib.loads(result) == {"values": [3, 5]}

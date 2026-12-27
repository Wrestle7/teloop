import codecs

import pytest

from book import render
from source_text import decode, expand


def test_bom_and_newline_handling():
    text = "甲\r\n乙\r\n\r\ufeff丙\u2028丁"
    for prefix, encoding in (
        (b"", "utf-8"), (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_BE, "utf-16-be"), (codecs.BOM_UTF16_LE, "utf-16-le"),
    ):
        data = prefix + text.encode(encoding)
        assert decode(data) == "甲\n乙\n\n\ufeff丙\u2028丁"
        assert render("a", {"a": data}, {}) == (
            "甲\n乙\n\n\ufeff丙\u2028丁\n", (("a", 1), ("a", 2), ("a", 3), ("a", 4))
        )
    with pytest.raises(UnicodeDecodeError):
        decode(b"\x80")
    assert render("a", {"a": b""}, {}) == ("", ())


def test_single_pass_and_escaping():
    variables = {"x": "${y}", "y": "done", "_": "", "1x": "bad", "字": "bad"}
    text = "$$${x}|$${y}|${x}|${y}|${z}|${_}|${1x}|${字}"
    assert expand(text, variables) == "$${y}|${y}|${y}|done|${z}||${1x}|${字}"
    assert render("top", {"top": b"${x}"}, {"x": "@include x"}) == (
        "@include x\n", (("top", 1),)
    )


def test_repeated_fragment_with_new_bindings():
    library = {
        "main": b"@let v=I\n@include src/${id}\n@let v=II\n@include ./src/a\n${v}",
        "src/a": b"@let v=${v}+\n@include ../part\n${v}",
        "part": "@let v=${v}零\r${v}\r".encode("utf-16"),
    }
    env = {"id": "a", "v": "base"}
    original = library.copy()
    assert render("main", library, env) == (
        "I+零\nI+\nII+零\nII+\nII\n",
        (("part", 2), ("src/a", 3), ("part", 2), ("src/a", 3), ("main", 5)),
    )
    assert env == {"id": "a", "v": "base"} and library == original


def test_cycle_chain_and_missing_file():
    library = {
        "index": b"@include x/a",
        "x/a": b"@include ./b",
        "x/b": b"@include ../x/./a",
    }
    with pytest.raises(ValueError) as cycle:
        render("index", library, {})
    assert cycle.value.args == (("index", "x/a", "x/b", "x/a"),)
    with pytest.raises(KeyError) as missing:
        render("x/a", {"x/a": b"@include ../lost"}, {})
    assert missing.value.args == ("lost",)

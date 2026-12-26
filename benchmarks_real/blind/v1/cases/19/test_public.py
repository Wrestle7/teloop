from pathlib import Path

import attr
import attrs
import pytest


def test_target():
    @attrs.define
    class Record:
        number: int

    @attrs.define(kw_only=True)
    class Note(Record):
        title: str

    assert [field.kw_only for field in attrs.fields(Note)] == [False, True]
    assert Note(7, title="draft") == Note(number=7, title="draft")
    with pytest.raises(TypeError):
        Note(7, "draft")


def test_regression():
    for module in (attr, attrs):
        local = Path.cwd() / "src" / module.__name__ / "__init__.py"
        assert Path(module.__file__).resolve() == local

    @attr.s(kw_only=True)
    class Legacy:
        code = attr.ib(kw_only=False)

    with pytest.raises(TypeError):
        Legacy(4)
    assert Legacy(code=4).code == 4

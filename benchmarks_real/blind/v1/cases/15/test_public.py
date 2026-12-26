from pathlib import Path

import attr
import attrs


def test_target():
    def document_parameters(cls, fields):
        return [field.evolve(metadata={"parameter": field.alias}) for field in fields]

    @attrs.define(field_transformer=document_parameters)
    class Entry:
        _path: str
        size: int
        owner: str = attrs.field(alias="author")

    names = [field.metadata["parameter"] for field in attrs.fields(Entry)]
    assert names == ["path", "size", "author"]
    assert Entry(path="docs", size=3, author="Li")._path == "docs"


def test_regression():
    for module in (attr, attrs):
        local = Path.cwd() / "src" / module.__name__ / "__init__.py"
        assert Path(module.__file__).resolve() == local

    @attrs.frozen
    class Frame:
        _width: int
        height: int

    frame = Frame(width=8, height=10)
    assert attrs.evolve(frame, height=11) == Frame(width=8, height=11)

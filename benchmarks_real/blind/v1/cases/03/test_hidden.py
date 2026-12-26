from typing import Generic, TypeVar

import attr
import pytest


def test_pair_specializations():
    key = TypeVar("key")
    value = TypeVar("value")

    @attr.s(auto_attribs=True)
    class Pair(Generic[key, value]):
        label: key
        content: value

    for concrete in (Pair[str, bytes], Pair[int, float], Pair[str, bytes]):
        try:
            fields = attr.fields(concrete)
        except TypeError as exc:
            raise AssertionError("每个特化类都应能先查询字段") from exc
        assert fields.label.type is key
        assert fields.content.type is value
        assert attr.has(concrete)
        assert fields == attr.fields(Pair)


def test_plain_class_and_instance():
    @attr.s
    class Marker:
        code = attr.ib(default="ready")

    assert attr.fields(Marker).code.default == Marker().code
    assert not attr.has(str)
    with pytest.raises(TypeError):
        attr.fields(8)

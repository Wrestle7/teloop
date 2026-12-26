from typing import Generic, TypeVar

import attrs


T = TypeVar("T")


def test_fields():
    @attrs.frozen
    class Batch(Generic[T]):
        items: list[T]
        offset: int = 0

    try:
        fields = attrs.fields(Batch[str])
    except TypeError as exc:
        raise AssertionError("参数化的 Batch 应能直接查询字段") from exc
    assert fields == attrs.fields(Batch)
    assert [field.name for field in fields] == ["items", "offset"]
    assert fields.items.type == list[T]
    assert fields.offset.default == 0
    assert attrs.has(Batch[str])


def test_undecorated():
    class Stream(Generic[T]):
        pass

    assert not attrs.has(Stream[bytes])
    try:
        attrs.fields(Stream[bytes])
    except attrs.exceptions.NotAnAttrsClassError:
        return
    except TypeError as exc:
        raise AssertionError("未装饰泛型应按未装饰类处理") from exc
    raise AssertionError("未装饰泛型不应返回字段")

import attrs
import pytest


def test_field():
    @attrs.frozen(kw_only=True)
    class Tile:
        width: int = attrs.field(kw_only=False)
        height: int

    assert attrs.fields(Tile).width.kw_only is False
    assert attrs.fields(Tile).height.kw_only is True
    assert Tile(6, height=8).width == 6
    with pytest.raises(TypeError):
        Tile(6, 8)


def test_force():
    @attrs.define
    class Line:
        number: int

    try:
        strict = attrs.define(kw_only=True, force_kw_only=True)
    except TypeError as exc:
        raise AssertionError("define 应接受强制关键字选项") from exc

    @strict
    class Item(Line):
        sku: str = attrs.field(kw_only=False)

    assert all(f.kw_only for f in attrs.fields(Item))
    assert Item(number=2, sku="A").sku == "A"
    with pytest.raises(TypeError):
        Item(2, sku="A")

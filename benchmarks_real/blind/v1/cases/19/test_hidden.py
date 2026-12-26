import attr
import pytest


def test_legacy_can_opt_out():
    @attr.s
    class Named:
        name = attr.ib()
        revision = attr.ib(kw_only=True)

    try:
        flexible = attr.s(kw_only=True, force_kw_only=False)
    except TypeError as exc:
        raise AssertionError("旧入口应允许选择字段级传参规则") from exc

    @flexible
    class Page(Named):
        number = attr.ib(kw_only=False)
        content = attr.ib()

    assert [f.kw_only for f in attr.fields(Page)] == [False, True, False, True]
    page = Page("guide", 3, revision=2, content="intro")
    assert (page.name, page.number) == ("guide", 3)
    with pytest.raises(TypeError):
        Page("guide", 2, 3, content="intro")


def test_legacy_inherited_default():
    @attr.s
    class Start:
        offset = attr.ib()

    @attr.s(kw_only=True)
    class Slice(Start):
        length = attr.ib()

    assert Slice(offset=1, length=4).offset == 1
    with pytest.raises(TypeError):
        Slice(1, length=4)

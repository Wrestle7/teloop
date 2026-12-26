import attr


def test_transform_by_alias():
    def select(cls, fields):
        for field in fields:
            if field.alias != "cache":
                yield field.evolve(alias="amount") if field.alias == "total" else field

    @attr.s(field_transformer=select)
    class Cart:
        _cache = attr.ib()
        _total = attr.ib()
        count = attr.ib()

    fields = attr.fields(Cart)
    assert [field.name for field in fields] == ["_total", "count"]
    assert Cart(amount=23, count=2)._total == 23
    assert fields._total.alias_is_default is False
    assert fields._total.evolve(name="_gross").alias == "amount"


def test_explicit_constructor_parameter():
    @attr.s
    class Section:
        _id = attr.ib(alias="section")

    item = Section(section=7)
    assert item._id == 7
    assert attr.evolve(item, section=8) == Section(8)

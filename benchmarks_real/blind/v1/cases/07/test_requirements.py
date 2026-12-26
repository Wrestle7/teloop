import pytest
from marshmallow import Schema, ValidationError, fields
from marshmallow.exceptions import StringNotCollectionError


def test_tuple():
    point = fields.Tuple((fields.Integer(), fields.Integer()))
    assert point.deserialize(["8", "3"]) == (8, 3)
    with pytest.raises(ValidationError) as caught:
        point.deserialize({8, 3})
    assert caught.value.messages == ["Not a valid tuple."]


def test_nested():
    class Point(Schema):
        x = fields.Integer()
        y = fields.Integer()

    selected = fields.Nested(Point, only=("x", "y"), exclude=["y"])
    assert selected.deserialize({"x": "21"}) == {"x": 21}
    for option in ("only", "exclude"):
        with pytest.raises(StringNotCollectionError):
            fields.Nested(Point, **{option: iter(["x"])})

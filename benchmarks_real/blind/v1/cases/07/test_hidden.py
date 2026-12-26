import pytest
from marshmallow import Schema, ValidationError, fields


def test_empty_non_sequences_are_still_invalid():
    schema = Schema(many=True)
    for value in (iter([]), frozenset(), {}.values(), b"", ""):
        with pytest.raises(ValidationError) as caught:
            schema.load(value)
        assert caught.value.messages == {"_schema": ["Invalid input type."]}


def test_ordered_fields_and_unrelated_iterables():
    pair = fields.Tuple([fields.Integer(), fields.Integer()])
    assert pair.deserialize(range(10, 12)) == (10, 11)
    assert fields.List(fields.Integer()).deserialize(iter(("2", "5"))) == [2, 5]
    assert Schema().load([], many=True) == []

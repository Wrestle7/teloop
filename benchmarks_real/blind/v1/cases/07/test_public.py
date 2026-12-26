from pathlib import Path

import marshmallow
from marshmallow import Schema, fields


class Event(Schema):
    count = fields.Integer(required=True)


def test_target():
    rows = ({"count": n} for n in range(3))
    assert Event().validate(rows, many=True) == {"_schema": ["Invalid input type."]}
    assert next(rows) == {"count": 0}


def test_regression():
    entry = Path.cwd() / "src" / "marshmallow" / "__init__.py"
    assert Path(marshmallow.__file__).resolve() == entry
    schema = Event(many=True)
    assert schema.load(({"count": "5"}, {"count": 9})) == [{"count": 5}, {"count": 9}]
    assert schema.validate([{"count": 3}, {}]) == {1: {"count": ["Missing data for required field."]}}

from pathlib import Path

import marshmallow
from marshmallow import Schema, fields, post_load


class Charges(Schema):
    cents = fields.Integer(required=True)

    @post_load(pass_many=True)
    def total(self, data, many, **kwargs):
        if many:
            data.append({"cents": sum(row["cents"] for row in data)})
        return data

    @post_load(pass_original=True)
    def trace(self, data, original, **kwargs):
        return data["cents"], original


def test_target():
    rows = [{"cents": "25"}, {"cents": "40"}]
    result = Charges().load(rows, many=True)
    assert result == [(25, {"cents": "25"}), (40, {"cents": "40"}), (65, None)]
    assert rows == [{"cents": "25"}, {"cents": "40"}]


def test_regression():
    entry = Path.cwd() / "src" / "marshmallow" / "__init__.py"
    assert Path(marshmallow.__file__).resolve() == entry
    assert Charges().load({"cents": "7"}) == (7, {"cents": "7"})

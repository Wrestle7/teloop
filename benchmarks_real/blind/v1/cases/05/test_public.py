from pathlib import Path

import marshmallow
from marshmallow import Schema, fields


class Address(Schema):
    city = fields.String(required=True)
    code = fields.Integer(required=True)


class Parcel(Schema):
    address = fields.Nested(Address, data_key="destination", required=True)


def test_target():
    data = {"destination": {"city": "泉州"}}
    schema = Parcel()
    assert schema.validate(data, partial=("address.code",)) == {}
    assert schema.load(data, partial=("address.code",)) == {"address": {"city": "泉州"}}


def test_regression():
    entry = Path.cwd() / "src" / "marshmallow" / "__init__.py"
    assert Path(marshmallow.__file__).resolve() == entry
    schema = Parcel()
    assert schema.load({"destination": {"city": "苏州", "code": "215000"}}) == {
        "address": {"city": "苏州", "code": 215000}
    }
    assert schema.load({}, partial=("address",)) == {}

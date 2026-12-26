from marshmallow import Schema, fields


class Item(Schema):
    units = fields.Integer(data_key="qty", required=True)
    sku = fields.String(required=True)


class Order(Schema):
    line = fields.Nested(Item, data_key="product")


class Batch(Schema):
    orders = fields.Nested(Order, many=True, data_key="rows")


def test_deep_batch():
    data = {"rows": [{"product": {"sku": "A"}}, {"product": {"sku": "B", "qty": "6"}}]}
    partial = ("orders.line.units",)
    assert Batch().validate(data, partial=partial) == {}
    assert Batch().load(data, partial=partial) == {
        "orders": [{"line": {"sku": "A"}}, {"line": {"sku": "B", "units": 6}}]
    }


def test_partial_does_not_skip_invalid_input():
    errors = Order(many=True).validate(
        [{"product": {"sku": "A", "qty": "two"}}], partial=True
    )
    assert errors == {0: {"product": {"qty": ["Not a valid integer."]}}}

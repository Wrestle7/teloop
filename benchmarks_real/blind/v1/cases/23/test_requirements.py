from marshmallow import Schema, fields, post_load


class Readings(Schema):
    value = fields.Integer(required=True)

    @post_load(pass_many=True)
    def summarize(self, rows, **kwargs):
        samples = [row["value"] for row in rows]
        if not samples:
            return [{"count": 0}]
        return rows + [{"min": min(samples)}, {"max": max(samples)}]

    @post_load(pass_original=True)
    def pair(self, item, original, **kwargs):
        return item, original


def test_empty():
    assert Readings(many=True).load([]) == [({"count": 0}, None)]


def test_multiple():
    rows = [{"value": "9"}, {"value": "-6"}, {"value": "3"}]
    assert Readings().load(rows, many=True) == [
        ({"value": 9}, {"value": "9"}),
        ({"value": -6}, {"value": "-6"}),
        ({"value": 3}, {"value": "3"}),
        ({"min": -6}, None),
        ({"max": 9}, None),
    ]

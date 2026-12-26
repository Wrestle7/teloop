from datetime import timedelta

from marshmallow import Schema, fields


def test_floor():
    field = fields.TimeDelta(precision="milliseconds")
    for us, expected in ((-1001, -2), (-1000, -1), (-1, -1), (0, 0), (999, 0), (1000, 1)):
        result = field.serialize("t", {"t": timedelta(microseconds=us)})
        assert type(result) is int
        assert result == expected


def test_boundary():
    class Span(Schema):
        days = fields.TimeDelta(precision="days")
        seconds = fields.TimeDelta(precision="seconds")

    delta = timedelta(days=800_000, microseconds=-1)
    result = Span().dump({"days": delta, "seconds": delta})
    assert result == {"days": 799_999, "seconds": 800_000 * 86_400 - 1}

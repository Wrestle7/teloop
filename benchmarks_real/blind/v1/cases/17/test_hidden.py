from datetime import timedelta

import pytest
from marshmallow import fields


def test_extremes_across_units():
    for unit in ("weeks", "days", "hours", "minutes", "seconds", "milliseconds", "microseconds"):
        field = fields.TimeDelta(precision=unit)
        step = timedelta(**{unit: 1})
        for duration in (timedelta.max, timedelta.min, -step - timedelta.resolution):
            got = field.serialize("span", {"span": duration})
            assert type(got) is int
            assert got == duration // step


def test_unit_options():
    with pytest.raises(ValueError):
        fields.TimeDelta(precision="months")
    minutes = fields.TimeDelta(precision="MINUTES")
    assert minutes.deserialize("-65") == timedelta(hours=-1, minutes=-5)

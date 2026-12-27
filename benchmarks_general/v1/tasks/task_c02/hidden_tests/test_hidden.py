from datetime import datetime, timedelta, timezone

import pytest

from clock_parse import parse
from ticklog import normalize, timeline


def test_mixed_signs_and_large_values_do_not_round():
    cases = {
        "-1 day, -0:-0:-0.000001999999": -86_400_000_001,
        "3:-2:0.5000009": 10_680_500_000,
        "-1:30": -30_000_000,
        "1000000000 days, 1:-60:-0.000001": 86_400_000_000_000_000_000 - 1,
        "-P1DT90M0.0000015S": -91_800_000_001,
        "P0D": 0,
        "PT0000000000H": 0,
        "PT3600.999999999999S": 3_600_999_999,
    }
    for text, expected in cases.items():
        result = parse(text)
        assert type(result) is int and result == expected


def test_reject_ambiguous_or_partial_matches():
    for bad in (
        "P", "-P", "PT", "P3DT", "P1H", "P2D1M", "PT-0.1S", "PT.5S", "PT1.0H",
        "1:2:3:4", "1:+2:3", "０.2", "2\n", " 2", "1:00.", "1.1234567890123",
        "12345678901", "PT12345678901S", "1 day,  2", True, None, b"1",
    ):
        assert parse(bad) is None


def test_canonical_floor_and_round_trips():
    assert normalize(-1) == "-1 days, 23:59:59.999999"
    assert normalize(-86_400_000_001) == "-2 days, 23:59:59.999999"
    for days in (-999999998, -2, -1, 0, 1, 999999998):
        for delta in (-1_234_567, -1, 0, 1, 60_000_000, 3_600_010_000):
            us = days * 86_400_000_000 + delta
            span = timedelta(microseconds=us)
            stamp = (datetime.min + timedelta(seconds=span.seconds)).strftime("%H:%M:%S")
            tail = f".{span.microseconds:06d}" if span.microseconds else ""
            assert normalize(us) == f"{span.days} days, {stamp}{tail}"
            assert parse(normalize(us)) == us


def test_westward_offsets_and_backward_steps():
    start = datetime.fromisoformat("2024-01-01T05:30:00+05:30")
    rows = timeline(start, iter(["-PT0.000001S", "PT0S", "0:-1:60.000001"]))
    last = datetime(2023, 12, 31, 23, 59, 59, 999999, timezone.utc)
    assert rows == (
        (last, "-1 days, 23:59:59.999999"),
        (last, "-1 days, 23:59:59.999999"),
        (datetime(2024, 1, 1, tzinfo=timezone.utc), "0 days, 00:00:00"),
    )
    assert all(t.utcoffset() == timedelta(0) for t, _ in rows)
    west = datetime.fromisoformat("2024-02-29T20:29:59.999999-03:30")
    shifted = timeline(west, ["0.000001", "PT0.0000009S"])
    midnight = (datetime(2024, 3, 1, tzinfo=timezone.utc), "0 days, 00:00:00.000001")
    assert shifted == (midnight, midnight)
    assert all(t.utcoffset() == timedelta(0) for t, _ in shifted)
    assert timeline(start, ()) == ()
    with pytest.raises(ValueError):
        timeline(start, ["PT0S", "PT", "PT1S"])
    with pytest.raises(ValueError):
        timeline(start.replace(tzinfo=None), [])

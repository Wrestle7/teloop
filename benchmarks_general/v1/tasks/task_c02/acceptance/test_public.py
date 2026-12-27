from datetime import datetime, timezone

from clock_parse import parse
from ticklog import normalize, timeline


def test_negative_components():
    assert parse("1:-2:-3.5") == 3_476_500_000
    assert parse("-PT1H2M3.5S") == -3_723_500_000
    assert parse("-0.125") == -125_000
    assert parse("PT1S1M") is None


def test_replay():
    start = datetime(2024, 2, 28, 23, 59, 59, tzinfo=timezone.utc)
    assert timeline(start, ["PT1S", "0.5"]) == (
        (datetime(2024, 2, 29, tzinfo=timezone.utc), "0 days, 00:00:01"),
        (datetime(2024, 2, 29, 0, 0, 0, 500000, timezone.utc), "0 days, 00:00:01.500000"),
    )
    assert parse(normalize(1_500_000)) == 1_500_000

import tomllib
from datetime import datetime, timedelta, timezone

import tomlkit


def test_fractional_offset_replacement():
    original = tomlkit.datetime("2023-01-01T00:00:00Z")
    for micros in (-1, 1, 59_999_999, 60_000_001):
        zone = timezone(timedelta(microseconds=micros))
        shifted = original.replace(tzinfo=zone)
        output = tomlkit.dumps({"log": {"time": shifted}})
        try:
            parsed = tomllib.loads(output)["log"]["time"]
        except tomllib.TOMLDecodeError as exc:
            raise AssertionError(f"替换时区后写出的值不可读 {output!r}") from exc
        assert parsed == datetime(2023, 1, 1, tzinfo=timezone.utc) - timedelta(microseconds=micros)
        assert parsed.utcoffset() == timedelta(0)
    assert original.as_string() == "2023-01-01T00:00:00Z"


def test_negative_whole_minutes():
    zone = timezone(-timedelta(hours=3, minutes=30))
    when = datetime(2022, 4, 20, 9, 10, 11, tzinfo=zone)
    result = tomlkit.dumps({"start": when})
    assert result == "start = 2022-04-20T09:10:11-03:30\n"
    assert tomllib.loads(result)["start"] == when

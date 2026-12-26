import tomllib
from datetime import datetime, timedelta, timezone

import tomlkit
from tomlkit.items import DateTime


def read_utc(item):
    source = "at = " + item.as_string()
    try:
        result = tomllib.loads(source)["at"]
    except tomllib.TOMLDecodeError as exc:
        raise AssertionError(f"无效的 TOML 日期时间 {source!r}") from exc
    assert result.utcoffset() == timedelta(0)
    return result


def test_negative():
    zone = timezone(-timedelta(hours=3, minutes=30, seconds=42))
    when = DateTime(2024, 2, 29, 23, 30, 0, 0, zone)
    assert read_utc(when) == datetime(2024, 3, 1, 3, 0, 42, tzinfo=timezone.utc)


def test_arithmetic():
    offset = timedelta(minutes=8, seconds=17)
    local = datetime(2023, 9, 2, 5, 45, 4, 716500, timezone(offset))
    wrapped = tomlkit.item(local)
    shift = timedelta(seconds=11, microseconds=250)
    assert read_utc(wrapped + shift) == (local + shift).astimezone(timezone.utc)
    assert wrapped.utcoffset() == offset
    assert wrapped.microsecond == 716500

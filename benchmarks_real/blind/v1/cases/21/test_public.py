import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import tomlkit


def test_target():
    zone = timezone(timedelta(seconds=30))
    when = datetime(2000, 1, 1, 0, 0, 5, tzinfo=zone)
    source = tomlkit.dumps({"when": when})
    try:
        parsed = tomllib.loads(source)["when"]
    except tomllib.TOMLDecodeError as exc:
        raise AssertionError(f"标准解析器无法读取 {source!r}") from exc
    assert parsed == datetime(1999, 12, 31, 23, 59, 35, tzinfo=timezone.utc)
    assert parsed.utcoffset() == timedelta(0)
    assert when.utcoffset() == timedelta(seconds=30)


def test_regression():
    assert Path(tomlkit.__file__).resolve() == Path.cwd() / "tomlkit" / "__init__.py"
    local = datetime(2024, 12, 2, 18, 30)
    zone = timezone(timedelta(hours=5, minutes=45))
    assert tomlkit.item(local).as_string() == "2024-12-02T18:30:00"
    assert tomlkit.item(local.replace(tzinfo=zone)).as_string() == "2024-12-02T18:30:00+05:45"

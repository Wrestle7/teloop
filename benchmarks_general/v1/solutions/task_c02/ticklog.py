"""Replay timestamp adjustments and format cumulative offsets."""

from datetime import timedelta, timezone

from clock_parse import parse


def normalize(us):
    days, rest = divmod(us, 86_400_000_000)
    hours, rest = divmod(rest, 3_600_000_000)
    minutes, rest = divmod(rest, 60_000_000)
    seconds, fraction = divmod(rest, 1_000_000)
    suffix = f".{fraction:06d}" if fraction else ""
    return f"{days} days, {hours:02d}:{minutes:02d}:{seconds:02d}{suffix}"


def timeline(start, steps):
    if start.utcoffset() is None:
        raise ValueError("naive start")
    origin = start.astimezone(timezone.utc)
    results = []
    total = 0
    for text in steps:
        offset = parse(text)
        if offset is None:
            raise ValueError("invalid duration")
        total += offset
        results.append((origin + timedelta(microseconds=total), normalize(total)))
    return tuple(results)

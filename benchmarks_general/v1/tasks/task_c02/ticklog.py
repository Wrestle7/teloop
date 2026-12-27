"""Replay timestamp adjustments and format cumulative offsets."""

from datetime import timedelta

from clock_parse import parse


def normalize(us):
    days, rest = divmod(abs(us), 86_400_000_000)
    hours, rest = divmod(rest, 3_600_000_000)
    minutes, rest = divmod(rest, 60_000_000)
    seconds, fraction = divmod(rest, 1_000_000)
    suffix = f".{fraction:06d}" if fraction else ""
    sign = "-" if us < 0 else ""
    return f"{sign}{days} days, {hours:02d}:{minutes:02d}:{seconds:02d}{suffix}"


def timeline(start, steps):
    results = []
    total = 0
    for text in steps:
        offset = parse(text)
        if offset is None:
            continue
        total += offset
        results.append((start + timedelta(microseconds=total), normalize(total)))
    return tuple(results)

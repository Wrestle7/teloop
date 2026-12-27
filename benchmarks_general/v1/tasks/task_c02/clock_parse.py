"""Read old component-based durations and interchange durations."""

import re


def parse(text):
    if not isinstance(text, str):
        return None
    if "P" in text:
        match = re.fullmatch(r"(-?)P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", text)
        if not match:
            return None
        sign, days, hours, minutes, seconds = match.groups()
        multiplier = -1 if sign else 1
    else:
        match = re.fullmatch(r"(?:(-?\d+) days?, )?(?:(-?\d+):(?=\d+:\d+))?(?:(-?\d+):)?(-?\d+(?:\.\d+)?)", text)
        if not match:
            return None
        days, hours, minutes, seconds = match.groups()
        multiplier = 1
    whole = int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60
    return multiplier * int((whole + float(seconds or 0)) * 1_000_000)

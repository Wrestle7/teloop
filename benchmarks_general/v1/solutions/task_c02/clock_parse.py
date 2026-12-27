"""Read old component-based durations and interchange durations."""

import re


NUMBER = r"[0-9]{1,10}"
SECONDS = NUMBER + r"(?:\.[0-9]{1,12})?"
LEGACY = re.compile(
    rf"(?:(-?{NUMBER}) days?, )?(?:(-?{NUMBER}):(?=-?{NUMBER}:))?"
    rf"(?:(-?{NUMBER}):)?(-?{SECONDS})"
)
EXCHANGE = re.compile(
    rf"(-?)P(?:({NUMBER})D)?(?:T(?:({NUMBER})H)?(?:({NUMBER})M)?(?:({SECONDS})S)?)?"
)


def parse(text):
    if not isinstance(text, str):
        return None
    legacy = LEGACY.fullmatch(text)
    multiplier = 1
    if legacy:
        days, hours, minutes, seconds = legacy.groups()
    else:
        exchange = EXCHANGE.fullmatch(text)
        if not exchange or text.endswith("T"):
            return None
        sign, days, hours, minutes, seconds = exchange.groups()
        if not any((days, hours, minutes, seconds)):
            return None
        multiplier = -1 if sign else 1

    head, _, tail = (seconds or "0").partition(".")
    fraction = int(tail[:6].ljust(6, "0"))
    if head.startswith("-"):
        fraction = -fraction
    whole = int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60
    return multiplier * ((whole + int(head)) * 1_000_000 + fraction)

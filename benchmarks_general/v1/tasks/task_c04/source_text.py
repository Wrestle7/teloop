"""Decode sources and expand inline references."""

import re


def decode(data):
    return data.decode("utf-8").replace("\r\n", "\n")


def expand(text, variables):
    def lookup(match):
        return variables.get(match.group(1), match.group(0))

    return re.sub(r"\$\{(\w+)\}", lookup, text)

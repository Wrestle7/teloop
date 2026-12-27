"""Decode sources and expand inline references."""

import codecs
import re


def decode(data):
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = data.decode("utf-16")
    else:
        text = data.decode("utf-8-sig")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def expand(text, variables):
    def lookup(match):
        if match.group(0) == "$$":
            return "$"
        return variables.get(match.group(1), match.group(0))

    return re.sub(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lookup, text)

"""Assemble a book and its source line map from in-memory documents."""

import posixpath
import re

from source_text import decode, expand


def render(entry, files, variables):
    lines, locations = [], []
    bindings = variables.copy()
    for number, line in enumerate(decode(files[entry]).splitlines(), 1):
        let = re.fullmatch(r"@let ([A-Za-z_]\w*)=(.*)", line)
        include = re.fullmatch(r"@include (\S+)", line)
        if let:
            bindings[let[1]] = expand(let[2], bindings)
        elif include:
            path = posixpath.join(posixpath.dirname(entry), include[1])
            for index, child in enumerate(decode(files[path]).splitlines(), 1):
                lines.append(child + "\n")
                locations.append((path, index))
        else:
            lines.append(expand(line, bindings) + "\n")
            locations.append((entry, number))
    return "".join(lines), tuple(locations)

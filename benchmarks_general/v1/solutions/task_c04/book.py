"""Assemble a book and its source line map from in-memory documents."""

import posixpath
import re

from source_text import decode, expand


def render(entry, files, variables):
    lines, locations = [], []

    def visit(path, inherited, ancestors):
        chain = ancestors + (path,)
        if path in ancestors:
            raise ValueError(chain)
        bindings = inherited.copy()
        rows = decode(files[path]).split("\n")
        if rows[-1] == "":
            rows.pop()
        for number, line in enumerate(rows, 1):
            let = re.fullmatch(r"@let ([A-Za-z_][A-Za-z0-9_]*)=(.*)", line)
            include = re.fullmatch(r"@include (\S+)", line)
            if let:
                bindings[let[1]] = expand(let[2], bindings)
            elif include:
                target = expand(include[1], bindings)
                child = posixpath.normpath(posixpath.join(posixpath.dirname(path), target))
                visit(child, bindings, chain)
            else:
                lines.append(expand(line, bindings) + "\n")
                locations.append((path, number))

    visit(entry, variables, ())
    return "".join(lines), tuple(locations)

"""Describe which output channels can be calibrated together."""

from collections import defaultdict

from wiring import paths


def audit(model):
    counts = paths(model)
    users = defaultdict(set)
    inputs = []
    for output, row in enumerate(counts):
        sources = {i for i, n in enumerate(row) if n}
        inputs.append(sources)
        for source in sources:
            users[source].add(output)

    groups = []
    seen = set()
    for first in range(len(counts)):
        if first in seen:
            continue
        group = {first}
        pending = [first]
        while pending:
            for source in inputs[pending.pop()]:
                new = users[source] - group
                pending.extend(new)
                group.update(new)
        groups.append(tuple(sorted(group)))
        seen.update(group)
    return {
        "depends": tuple(tuple(map(bool, row)) for row in counts),
        "independent": tuple(
            sum(row) == 1 and len(users[row.index(1)]) == 1 for row in counts
        ),
        "groups": tuple(groups),
    }

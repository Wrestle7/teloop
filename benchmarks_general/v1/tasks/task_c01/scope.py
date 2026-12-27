"""Describe which output channels can be calibrated together."""

from wiring import paths


def audit(model):
    counts = paths(model)
    inputs = [{i for i, n in enumerate(row) if n} for row in counts]
    groups = []
    remaining = set(range(len(inputs)))
    while remaining:
        first = min(remaining)
        group = {first} | {i for i in remaining if inputs[first] & inputs[i]}
        remaining -= group
        groups.append(tuple(sorted(group)))
    return {
        "depends": tuple(tuple(map(bool, row)) for row in counts),
        "independent": tuple(len(sources) == 1 for sources in inputs),
        "groups": tuple(groups),
    }

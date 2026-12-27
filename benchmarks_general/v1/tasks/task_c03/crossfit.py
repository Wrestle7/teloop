"""Build ordered training and validation pairs."""

from fold_plan import partition


def splits(labels, k, *, seed=None, gap=0):
    tests = partition(labels, k, seed=seed)
    pairs = []
    for test in tests:
        first, last = min(test) - gap, max(test) + gap
        train = tuple(i for i in range(len(labels)) if i < first or i > last)
        pairs.append((train, test))
    return tuple(pairs)

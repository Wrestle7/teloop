"""Build ordered training and validation pairs."""

from fold_plan import partition


def splits(labels, k, *, seed=None, gap=0):
    if type(gap) is not int or gap < 0:
        raise ValueError("gap")
    tests = partition(labels, k, seed=seed)
    n = sum(map(len, tests))
    pairs = []
    for test in tests:
        train = []
        start = 0
        for position in test:
            train.extend(range(start, position - gap))
            start = position + gap + 1
        train.extend(range(start, n))
        pairs.append((tuple(train), test))
    return tuple(pairs)

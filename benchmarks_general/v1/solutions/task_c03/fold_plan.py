"""Partition positions of each class for cross validation."""

from random import Random


def partition(labels, k, *, seed=None):
    if seed is not None and type(seed) is not int:
        raise ValueError("seed")
    groups = {}
    for i, label in enumerate(labels):
        if not isinstance(label, str) or not label:
            raise ValueError("class")
        groups.setdefault(label, []).append(i)
    count = sum(map(len, groups.values()))
    if type(k) is not int or not 2 <= k <= min(100, count):
        raise ValueError("fold count")
    buckets = [[] for _ in range(k)]
    rng = Random(seed) if seed is not None else None
    start = 0
    for positions in groups.values():
        if rng is not None:
            rng.shuffle(positions)
        size, extra = divmod(len(positions), k)
        cursor = 0
        for fold, bucket in enumerate(buckets):
            end = cursor + size + ((fold - start) % k < extra)
            bucket.extend(positions[cursor:end])
            cursor = end
        start = (start + extra) % k
    return tuple(tuple(sorted(b)) for b in buckets)

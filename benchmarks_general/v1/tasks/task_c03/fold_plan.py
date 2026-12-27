"""Partition positions of each class for cross validation."""

from random import Random


def partition(labels, k, *, seed=None):
    groups = {}
    for i, label in enumerate(labels):
        groups.setdefault(label, []).append(i)
    if k < 2 or k > sum(map(len, groups.values())):
        raise ValueError("fold count")
    buckets = [[] for _ in range(k)]
    for positions in groups.values():
        size, extra = divmod(len(positions), k)
        cursor = 0
        for fold, bucket in enumerate(buckets):
            end = cursor + size + (fold < extra)
            bucket.extend(positions[cursor:end])
            cursor = end
    if seed is not None:
        Random(seed).shuffle(buckets)
    return tuple(tuple(sorted(b)) for b in buckets)

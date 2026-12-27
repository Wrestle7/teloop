from fractions import Fraction
from itertools import product

import pytest

from bins import aggregate
from hexgrid import locate


def test_nearest_against_larger_exhaustive_window():
    # Integer coordinate transform: 4 * squared distance = (2a+b)^2 + 3b^2.
    centers = tuple(product(range(-6, 7), repeat=2))
    for scale in (2, 3, 5, 6):
        for x, y in product(range(-8, 9), repeat=2):
            def metric(center):
                q, r = center
                h = 2 * x + y - scale * (2 * q + r)
                return h * h + 3 * (y - scale * r) ** 2

            expected = min(centers, key=metric)
            result = locate((x, y), scale=scale)
            assert result == expected
            assert all(type(i) is int for i in result)
    huge = 10**24
    assert locate((6 * huge + 2, 6 * huge + 3), scale=6) == (huge, huge + 1)
    assert aggregate([(-1, 0), (1, 0)], 0, scale=2, mincnt=1) == ((0, 0, 1, 1),)


def test_full_window_and_zero_threshold():
    for radius in range(5):
        cells = [
            (q, r) for q, r in product(range(-radius, radius + 1), repeat=2)
            if -radius <= q + r <= radius
        ]
        assert len(cells) == 1 + 3 * radius * (radius + 1)
        counts = aggregate([], radius)
        assert counts == tuple((q, r, 0, 0) for q, r in cells)
        assert all(type(v) is int for row in counts for v in row)
        assert aggregate([], radius, values=[]) == ()
        assert aggregate([], radius, values=[], mincnt=0) == tuple(
            (q, r, 0, None) for q, r in cells
        )


def test_one_shot_missing_measurements_and_exact_means():
    points = [(0, 0)] * 4 + [(1, -1)] * 3 + [(0, 1), (2, 1)]
    values = [10**30, 1, None, 0, None, 0, -3, 6, 10**40]
    rows = aggregate(iter(points), 1, values=iter(values), mincnt=2)
    assert rows == (
        (0, 0, 3, Fraction(10**30 + 1, 3)), (1, -1, 2, Fraction(-3, 2))
    )
    assert all(type(v) is int for row in rows for v in row[:3])
    assert all(type(row[3]) in (Fraction, int) for row in rows)
    assert aggregate([(0, 0)], 0, values=[None], mincnt=0) == ((0, 0, 0, None),)
    assert aggregate([(0, 0)], 0, values=[0]) == ((0, 0, 1, 0),)


def test_validate_before_dropping_unusable_points():
    for point in ((1,), (1, 1, 1), (False, 0), (1.0, 0), [1, 0], None):
        with pytest.raises(ValueError):
            locate(point)
        with pytest.raises(ValueError):
            aggregate([point], 1, values=[None])
    for values in ([], [1, 2], [True], [4.0]):
        with pytest.raises(ValueError):
            aggregate(iter([(7, 7)]), 0, values=iter(values))
    for bad in (0, False, 0.25, -1):
        with pytest.raises(ValueError):
            locate((0, 0), scale=bad)
        with pytest.raises(ValueError):
            aggregate([], 0, scale=bad)
    for bad in (-1, True, 2.0):
        with pytest.raises(ValueError):
            aggregate([], 0, mincnt=bad)
    for bad in (-1, True, 2.0, 121):
        with pytest.raises(ValueError):
            aggregate([], bad)

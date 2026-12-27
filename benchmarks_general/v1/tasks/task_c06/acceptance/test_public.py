from bins import aggregate
from hexgrid import locate


def test_exact_threshold():
    points = [(0, 0), (0, 0), (1, 0)]
    assert aggregate(points, 1, mincnt=2) == ((0, 0, 2, 2),)
    assert aggregate(points, 1, values=[2, 6, 8], mincnt=2) == ((0, 0, 2, 4),)


def test_centers_and_window():
    assert locate((-5, 5), scale=5) == (-1, 1)
    points = [(0, 5), (5, 5), (-5, 5), (10, 0)]
    assert aggregate(points, 1, mincnt=1, scale=5) == (
        (-1, 1, 1, 1), (0, 1, 1, 1)
    )

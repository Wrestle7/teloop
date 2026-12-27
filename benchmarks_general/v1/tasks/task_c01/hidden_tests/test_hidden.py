import pytest

from scope import audit
from wiring import paths


def test_indirect_overlap_and_constant_channels():
    model = ("stage", 5, ((1,), (), (3, 1), (2,), (3, 0), (0,), (4, 4), ()))
    report = audit(model)
    assert report["groups"] == ((0, 2, 4, 5), (1,), (3,), (6,), (7,))
    assert report["independent"] == (False, False, False, True, False, False, False, False)
    assert all(type(i) is int for group in report["groups"] for i in group)
    assert all(type(flag) is bool for flag in report["independent"])
    assert all(type(flag) is bool for row in report["depends"] for flag in row)


def test_nested_rectangles_and_repeated_paths():
    a = ("stage", 2, ((0, 0), (1,), (0, 1)))
    b = ("stage", 3, ((2, 0, 0), (), (1,)))
    c = ("stage", 2, ((1,), (0,), (1, 1)))
    model = ("join", ("stage", 1, ((), (0,))), ("overlay", ("then", a, b), c))
    actual = paths(model)
    assert actual == ((0, 0, 0), (1, 0, 0), (0, 5, 2), (0, 1, 0), (0, 0, 3))
    assert all(type(cell) is int for row in actual for cell in row)
    report = audit(model)
    assert report["groups"] == ((0,), (1,), (2, 3, 4))
    assert report["depends"] == tuple(tuple(n > 0 for n in row) for row in actual)
    assert all(type(flag) is bool for row in report["depends"] for flag in row)


def test_exhaustive_two_wire_routes():
    # Enumerate the complete routes, independently of the matrix representation.
    from itertools import product

    rows = ((), (0,), (1,), (0, 0), (1, 0))
    for first, second, last in product(rows, repeat=3):
        source = ("stage", 2, (first, second))
        sink = ("stage", 2, (last,))
        routes = [i for link in last for i in (first, second)[link]]
        model = ("then", source, sink)
        assert paths(model) == ((routes.count(0), routes.count(1)),)
        assert audit(model)["independent"] == (len(routes) == 1,)


def test_no_silent_truncation_or_invalid_indices():
    a = ("stage", 2, ((1,),))
    b = ("stage", 1, ((0,),))
    for bad in [
        ("then", a, a), ("overlay", a, b), ("overlay", a, ("stage", 2, ((), ()))),
        ("stage", 2, ((-1,),)), ("stage", 2, ((False,),)), ("stage", True, ((),)),
        ("stage", 1, ()), ("stage", 2, ((2,),)), ("mix", a, b), ("join", a, ()),
    ]:
        for inspect in (paths, audit):
            with pytest.raises(ValueError):
                inspect(bad)

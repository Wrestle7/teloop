from scope import audit
from wiring import paths


def test_packed_axes():
    pair = ("stage", 2, ((0, 1), (0, 1)))
    axis = ("stage", 1, ((0,),))
    packed = ("join", pair, ("join", axis, axis))
    flat = ("join", ("join", pair, axis), axis)
    assert paths(packed) == paths(flat) == (
        (1, 1, 0, 0), (1, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1)
    )
    doubled = ("overlay", pair, pair)
    assert paths(("then", doubled, ("stage", 2, ((0, 1),)))) == ((4, 4),)


def test_calibration_report():
    fork = ("stage", 2, ((0,), (0,), (1,)))
    combine = ("stage", 3, ((0, 2), (1, 2), ()))
    model = ("join", ("then", fork, combine), ("stage", 1, ((0,),)))
    assert audit(model) == {
        "depends": (
            (True, True, False), (True, True, False),
            (False, False, False), (False, False, True),
        ),
        "independent": (False, False, False, True),
        "groups": ((0, 1), (2,), (3,)),
    }

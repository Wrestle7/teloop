from crossfit import splits
from fold_plan import partition


def test_membership_changes():
    labels = ["first"] * 8 + ["second"] * 8
    plain = partition(labels, 8)
    shuffled = partition(labels, 8, seed=7)
    assert set(shuffled) != set(plain)
    assert shuffled == partition(labels, 8, seed=7)
    assert all(len(pair) == 2 and pair[0] < 8 <= pair[1] for pair in shuffled)


def test_one_window():
    assert splits(["same"] * 6, 3, gap=1) == (
        ((3, 4, 5), (0, 1)),
        ((0, 5), (2, 3)),
        ((0, 1, 2), (4, 5)),
    )

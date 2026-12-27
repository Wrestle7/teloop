from collections import Counter
from random import Random, getstate

import pytest

from crossfit import splits
from fold_plan import partition


def test_rare_strata_do_not_restart_quotas():
    labels = list("zzzzzaabbc")
    # Slots 7 and 8 give class b quotas in folds 3 and 0. Fold 0 is served first.
    assert partition(iter(labels), 4) == ((0, 1, 7), (2, 5, 9), (3, 6), (4, 8))
    assert partition("abcde", 5) == ((0,), (1,), (2,), (3,), (4,))
    for k in range(2, 11):
        test_folds = partition(labels, k, seed=0)
        assert sorted(i for fold in test_folds for i in fold) == list(range(len(labels)))
        counts = [len(fold) for fold in test_folds]
        assert max(counts) - min(counts) <= 1
        for label in set(labels):
            counts = [sum(labels[i] == label for i in fold) for fold in test_folds]
            assert max(counts) - min(counts) <= 1


def test_random_protocol_preserves_position_identity():
    labels = list("文bbb文a文a文文b文文ca")
    original = labels.copy()
    state = getstate()
    for seed in (0, 19, -907):
        folds = partition(labels, 4, seed=seed)
        assert len(folds) == 4
        assert all(type(i) is int for fold in folds for i in fold)
        rng = Random(seed)
        slot = 0
        for label in dict.fromkeys(original):
            positions = [i for i, item in enumerate(original) if item == label]
            rng.shuffle(positions)
            quota = Counter(i % 4 for i in range(slot, slot + len(positions)))
            slot += len(positions)
            for j, fold in enumerate(folds):
                expected = sorted(positions[:quota[j]])
                del positions[:quota[j]]
                assert [i for i in fold if original[i] == label] == expected
        renamed = [str(-ord(label)) for label in labels]
        assert folds == partition(iter(renamed), 4, seed=seed)
    assert getstate() == state
    assert labels == original


def test_train_is_exact_complement_of_neighborhoods():
    labels = "xyyxzzx" * 6
    for gap in (0, 1, 2, 5, 50):
        expected_tests = partition(labels, 5, seed=3)
        pairs = splits(iter(labels), 5, seed=3, gap=gap)
        assert isinstance(pairs, tuple) and len(pairs) == 5
        for (train, actual), test in zip(pairs, expected_tests):
            assert all(type(i) is int for i in train + actual)
            assert actual == test
            assert train == tuple(
                i for i in range(len(labels)) if all(abs(i - j) > gap for j in test)
            )


def test_invalid_parameters():
    for make in (partition, splits):
        for labels, k, seed in [
            ([], 2, None), ("a", 2, None), ("aa", 1, None), ("abc", 2.0, 1),
            ("a" * 102, 101, 4), (["a", ""], 2, 4), (["a", 2], 2, None),
            ("abc", 2, False), ("abc", 2, "0"),
        ]:
            with pytest.raises(ValueError):
                make(iter(labels), k, seed=seed)
    for gap in (-1, 1.5, False):
        with pytest.raises(ValueError):
            splits("abb", 2, gap=gap)

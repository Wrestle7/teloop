import csv
import json
from collections import defaultdict
from itertools import permutations
from pathlib import Path


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))
    assert set(data["bill"]) == {f"A{i}" for i in range(1, 6)}, "需要完整的五晚片单"
    return data


def filmography():
    wins, entries = defaultdict(set), defaultdict(set)
    for edition in (89, 92):
        path = Path(f"acceptance/academy{edition}.csv")
        with path.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                wins[row["winner"]].add(row["category"])
                for movie in [row["winner"], *row["other_nominees"].split()]:
                    entries[movie].add(row["category"])
    return wins, entries


def test_both_actually_won():
    wins, _ = filmography()
    for left, row in read()["bill"].items():
        assert row["focus"] in wins[left] & wins[row["partner"]]


def test_all_common_nominations():
    _, entries = filmography()
    for left, row in read()["bill"].items():
        assert set(row["shared"]) == entries[left] & entries[row["partner"]]


def test_global_best_uses_all_movies():
    data = read()
    wins, entries = filmography()
    first = sorted(key for key in entries if key.startswith("A"))
    second = sorted(key for key in entries if key.startswith("B"))
    results = {}
    for order in permutations(second):
        schedule = list(zip(first, order))
        if all(wins[a] & wins[b] for a, b in schedule):
            results[order] = sum(len(entries[a] & entries[b]) for a, b in schedule)
    selected = tuple(data["bill"][a]["partner"] for a in first)
    assert selected in results
    assert data["total"] == results[selected] == max(results.values())

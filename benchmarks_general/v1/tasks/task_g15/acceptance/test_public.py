import csv
import json
from itertools import pairwise
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def rows(file):
    with Path("acceptance", file).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


LINES = {frozenset(pair): r["line"] for r in rows("lines.csv") for pair in pairwise(r["stations"].split())}


def plans():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {r["scenario"] for r in rows("scenarios.csv")}
    for plan in data.values():
        assert isinstance(plan, dict) and set(plan) == {"routes", "mandatory"}
        assert isinstance(plan["routes"], list) and len(plan["routes"]) in {1, 2}
        yield plan


def test_station_chains():
    for plan in plans():
        for route in plan["routes"]:
            assert set(route) == {"stations", "changes", "minutes"}
            path = route["stations"]
            assert isinstance(path, list) and len(path) >= 2
            assert path[0] == "HY" and path[-1] == "E3" and len(path) == len(set(path))
            assert all(frozenset(pair) in LINES for pair in pairwise(path))
            assert type(route["minutes"]) is int and route["minutes"] > 0


def test_transfer_links():
    hubs = {r["station"] for r in rows("hubs.csv")}
    for plan in plans():
        mandatory = plan["mandatory"]
        assert mandatory == sorted(set(mandatory)) and set(mandatory) <= hubs
        for route in plan["routes"]:
            path = route["stations"]
            services = [LINES[frozenset(pair)] for pair in pairwise(path)]
            assert route["changes"] == [s for s, (a, b) in zip(path[1:], pairwise(services)) if a != b]
            assert set(mandatory) <= set(route["changes"]) and len(route["changes"]) <= 3

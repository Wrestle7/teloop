import csv
import json
from itertools import combinations, pairwise
from pathlib import Path


def rows(file):
    with Path("acceptance", file).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


LINES = {r["line"]: (r["stations"].split(), int(r["minutes_per_edge"])) for r in rows("lines.csv")}
HUBS = {r["station"]: int(r["transfer_min"]) for r in rows("hubs.csv")}


def routes(scenario, path=("HY",), service=None, changes=(), duration=0):
    start = path[-1]
    for name, (line, price) in LINES.items():
        if service == name or start not in line:
            continue
        for stations in (line, line[::-1]):
            chain = path
            cost = duration + (HUBS[start] if service else 0)
            transfers = changes + ((start,) if service else ())
            for station in stations[stations.index(start) + 1:]:
                if station in chain or {chain[-1], station} == set(scenario["closed_edge"].split()):
                    break
                chain = (*chain, station)
                cost += price
                if station == "E3":
                    yield chain, (cost, transfers)
                elif station in HUBS and station != scenario["closed_transfer"] and len(transfers) < 3:
                    yield from routes(scenario, chain, name, transfers, cost)


def plans():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"))
    for scenario in rows("scenarios.csv"):
        plan = data[scenario["scenario"]]
        assert isinstance(plan, dict) and plan["routes"]
        yield plan, dict(routes(scenario))


def test_scenario_and_cost():
    for plan, choices in plans():
        for route in plan["routes"]:
            path = tuple(route["stations"])
            assert path in choices and choices[path] == (route["minutes"], tuple(route["changes"]))


def test_necessary_hubs():
    for plan, choices in plans():
        must = set.intersection(*(set(changes) for _, changes in choices.values()))
        assert plan["mandatory"] == sorted(must)


def test_redundancy_then_worst_and_sum():
    def middle(path):
        return {frozenset(pair) for pair in pairwise(path[1:-1])}

    for plan, choices in plans():
        pairs = []
        for (a, (ta, ha)), (b, (tb, hb)) in combinations(choices.items(), 2):
            if middle(a).isdisjoint(middle(b)) and set(ha).isdisjoint(hb):
                pairs.append((max(ta, tb), ta + tb))
        selected = plan["routes"]
        if not pairs:
            assert len(selected) == 1 and selected[0]["minutes"] == min(t for t, _ in choices.values())
            continue
        assert len(selected) == 2
        first, second = selected
        assert middle(first["stations"]).isdisjoint(middle(second["stations"]))
        assert set(first["changes"]).isdisjoint(second["changes"])
        times = [r["minutes"] for r in selected]
        assert (max(times), sum(times)) == min(pairs)

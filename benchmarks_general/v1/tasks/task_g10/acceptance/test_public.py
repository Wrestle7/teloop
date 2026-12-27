import csv
import json
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def plans():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {f"{n:02}" for n in range(2, 15)}
    for day, row in data.items():
        if isinstance(row, str):
            assert row in {"NO_START", "NO_NORTH", "NO_SOUTH", "NO_HOME"}
        else:
            assert isinstance(row, dict) and set(row) == {"legs", "wait_min", "finish_edt"}
            yield day, row


def test_days_and_routes():
    with Path("acceptance/legs.csv").open(encoding="utf-8", newline="") as source:
        route = {r["leg"]: r["from"] + r["to"] for r in csv.DictReader(source)}
    for start, plan in plans():
        legs = plan["legs"]
        assert isinstance(legs, list) and len(legs) == 4
        assert legs[0][:2] == start
        for leg, pair in zip(legs, ["GW", "WR", "RW", "WG"]):
            assert leg[:2] in {f"{n:02}" for n in range(2, 19)}
            assert leg[2] == "-" and route.get(leg[3:]) == pair


def test_waits_and_zone():
    with Path("acceptance/legs.csv").open(encoding="utf-8", newline="") as source:
        arrivals = {r["leg"]: r["arrive_cdt"] for r in csv.DictReader(source)}
    for _, plan in plans():
        waits = plan["wait_min"]
        assert isinstance(waits, list) and len(waits) == 3
        assert all(type(w) is int and lo <= w <= hi for w, (lo, hi) in
                   zip(waits, [(1080, 4320), (2160, 5760), (75, 1800)]))
        day, ship = plan["legs"][-1].split("-")
        hour, minute = arrivals[ship].split(":")
        assert plan["finish_edt"] == f"{day} {int(hour) + 1:02}:{minute}"

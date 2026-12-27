import csv
import json
from collections import Counter
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {"first", "freeze", "final", "stops"}
    return data


def test_quota_ledger():
    with Path("acceptance/depots.csv").open(encoding="utf-8", newline="") as source:
        caps = {r["state"]: int(r["limit"]) for r in csv.DictReader(source)}
    data = read()
    for name in ("first", "final"):
        totals = data[name]
        assert isinstance(totals, dict) and totals.keys() == caps.keys()
        assert all(type(n) is int and n >= 2 for n in totals.values())
        assert sum(totals.values()) == 80
    assert all(data["final"][k] <= v for k, v in caps.items())
    assert isinstance(data["freeze"], list)
    seen = set()
    for group in data["freeze"]:
        assert isinstance(group, list) and group and group == sorted(set(group))
        assert set(group) <= caps.keys() - seen
        seen.update(group)


def test_dispatch_ledger():
    data = read()
    with Path("dispatch.csv").open(encoding="utf-8", newline="") as source:
        header, *rows = csv.reader(source, strict=True)
    assert header == ["run", "state", "boxes"] and rows
    assert type(data["stops"]) is int and data["stops"] == len(rows)
    seen, totals = set(), Counter()
    for row in rows:
        assert len(row) == 3
        run, state, n = row
        assert run in {"A", "B", "C", "D"} and state in data["final"]
        assert (run, state) not in seen and n.isascii() and n.isdecimal() and int(n) >= 2
        seen.add((run, state))
        totals[state] += int(n)
    assert dict(totals) == data["final"]

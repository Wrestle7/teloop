import csv
import json
from datetime import date
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {"baseline", "sensitive", "purchases", "credits", "expedited"}
    with Path("acceptance/jobs.csv").open(encoding="utf-8", newline="") as source:
        jobs = {r["id"]: r for r in csv.DictReader(source)}
    return data, jobs


def test_dependencies():
    data, jobs = read()
    sensitive = data["sensitive"]
    assert sensitive == sorted(set(sensitive)) and set(sensitive) <= jobs.keys()
    for key in ("baseline", "expedited"):
        schedule = data[key]
        assert isinstance(schedule, dict) and schedule.keys() == jobs.keys()
        for name, pair in schedule.items():
            assert isinstance(pair, list) and len(pair) == 2
            assert all(date.fromisoformat(s).isoformat() == s for s in pair)
            assert "2026-03-11" <= pair[0] <= pair[1]
            assert all(schedule[p][1] < pair[0] for p in jobs[name]["after"].split())


def test_purchase_ledger():
    data, jobs = read()
    purchases = data["purchases"]
    assert purchases == sorted(set(purchases))
    assert all(k in jobs and int(jobs[k]["save"]) > 0 for k in purchases)
    assert type(data["credits"]) is int
    assert data["credits"] == sum(int(jobs[k]["credits"]) for k in purchases)
    assert data["expedited"]["K"][1] <= "2026-04-08"

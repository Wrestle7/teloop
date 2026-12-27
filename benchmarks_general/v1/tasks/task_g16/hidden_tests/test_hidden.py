import csv
import json
from datetime import date, timedelta
from graphlib import TopologicalSorter
from itertools import combinations
from pathlib import Path


def rows(name):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


JOBS = {r["id"]: r for r in rows("jobs.csv")}
PARENTS = {k: r["after"].split() for k, r in JOBS.items()}
ORDER = list(TopologicalSorter(PARENTS).static_order())
CLOSED = {date.fromisoformat(r["day"]): set(r["regions"].split()) for r in rows("closures.csv")}


def schedule(bought=(), delayed=None):
    dates = {}
    for k in ORDER:
        job = JOBS[k]
        regions = set(job["regions"].split())
        days = int(job["days"]) + (delayed == k)
        if k in bought:
            days -= int(job["save"])
        cursor = max((dates[p][-1] for p in PARENTS[k]), default=date(2026, 3, 10))
        working = []
        while len(working) < days:
            cursor += timedelta(days=1)
            if cursor.weekday() < 5 and regions.isdisjoint(CLOSED.get(cursor, set())):
                working.append(cursor)
        dates[k] = working
    return {k: [dates[k][0].isoformat(), dates[k][-1].isoformat()] for k in dates}


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8"))


def test_regular_and_early_start():
    data = read()
    assert data["baseline"] == schedule()
    assert data["expedited"] == schedule(data["purchases"])


def test_one_day_sensitivity():
    finish = schedule()["K"][-1]
    assert read()["sensitive"] == sorted(k for k in JOBS if schedule(delayed=k)["K"][-1] > finish)


def test_minimum_cost_and_count():
    data = read()
    eligible = [k for k in JOBS if int(JOBS[k]["save"]) > 0]
    best = min((sum(int(JOBS[k]["credits"]) for k in subset), n)
               for n in range(len(eligible) + 1) for subset in combinations(eligible, n)
               if schedule(subset)["K"][-1] <= "2026-04-08")
    assert (data["credits"], len(data["purchases"])) == best

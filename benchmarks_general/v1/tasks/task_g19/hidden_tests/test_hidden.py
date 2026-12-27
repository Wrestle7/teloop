import csv
import json
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path


def rows(file):
    with Path("acceptance", file).open(encoding="utf-8", newline="") as fp:
        return list(csv.DictReader(fp))


def report():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_day_accounting_vs_coverage():
    source = rows("hours.csv")
    reconciled, full = [], []
    for d in rows("daily.csv"):
        items = [r for r in source if r["dteday"] == d["dteday"]]
        ok = all(int(r["cnt"]) == int(r["casual"]) + int(r["registered"]) for r in [d, *items])
        if ok and all(int(d[k]) == sum(int(r[k]) for r in items) for k in ("casual", "registered", "cnt")):
            reconciled.append(int(d["instant"]))
        if sorted(int(r["hr"]) for r in items) == list(range(24)):
            full.append(int(d["instant"]))
    assert report()["reconciled"] == sorted(reconciled)
    assert report()["complete"] == sorted(full)


def test_identical_hours():
    by_date = {date.fromisoformat(d["dteday"]): int(d["instant"]) for d in rows("daily.csv")}
    hours = defaultdict(dict)
    for row in rows("hours.csv"):
        hours[date.fromisoformat(row["dteday"])][int(row["hr"])] = row
    panels = report()["panels"]
    for day in sorted(by_date)[-3:]:
        a, b = (day - timedelta(days=n) for n in (14, 7))
        common = hours[a].keys() & hours[b].keys() & hours[day].keys()
        panel = panels[str(by_date[day])]
        assert panel["controls"] == [by_date[a], by_date[b]]
        assert panel["span"] == [min(common), max(common)]
        for field, dates in (("observed", [day]), ("reference_pair", [a, b])):
            assert panel[field] == [sum(int(hours[d][h][k]) for d in dates for h in common)
                                    for k in ("casual", "registered", "cnt")]


def test_peak_and_aggregate():
    data = report()
    assert data["pooled_bp"] == [-6609, -4307, -4586]
    assert data["interpretation"] == "observed_only"
    assert data["panels"]["668"]["rush_bp"] is None and data["panels"]["669"]["rush_bp"] is None
    assert data["panels"]["670"]["rush_bp"] == [-5623, -2209, -2492]

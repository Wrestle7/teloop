import csv
import json
from collections import Counter
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path


def rows(file):
    with Path("acceptance", file).open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


KICK = {r["id"]: datetime.fromisoformat(r["day"] + " " + r["kickoff"]) for r in rows("fixtures.csv")}
DAYS = sorted({at.date() for at in KICK.values()})
CREWS = [r["desk"] for r in rows("desks.csv")]


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"))
    assert isinstance(data["roster"], dict) and data["roster"].keys() == KICK.keys()
    return data


def rolling():
    for start in DAYS[:-2]:
        selected = [k for k in sorted(KICK, key=KICK.get)
                    if 0 <= (KICK[k].date() - start).days < 3]
        need, cap = 2 * len(selected), 2 * len(CREWS)
        yield dict(matches=selected, need=need, regular_cap=cap, shortfall=max(0, need - cap))


def test_rest_and_completeness():
    data = read()
    report = []
    for code in CREWS:
        shifts = sorted((KICK[k], k) for k, crew in data["roster"].items() for c in crew if c == code)
        for (a, first), (b, second) in pairwise(shifts):
            assert a.date() != b.date()
            gap = (b - timedelta(minutes=30)) - (a + timedelta(hours=4))
            assert gap >= timedelta(hours=18)
            if (b.date() - a.date()).days == 1:
                report.append([code, first, second, gap // timedelta(minutes=1)])
    assert sorted(data["breaks"]) == sorted(report)


def test_rolling_limit_and_certificate():
    data = read()
    assert data["windows"] == list(rolling())
    for window in rolling():
        counts = Counter(c for k in window["matches"] for c in data["roster"][k] if c != "Z")
        assert all(n <= 2 for n in counts.values())


def test_purchase_bound_attained():
    data = read()
    invoices = [k for k, crew in data["roster"].items() for c in crew if c == "Z"]
    # 任何班表都至少要填满最大单窗缺口，晚场采购下界是零。可行证书同时达到两界。
    assert len(invoices) == data["outsourced"] == max(w["shortfall"] for w in rolling())
    assert sum(KICK[k].hour == 21 for k in invoices) == data["late"] == 0

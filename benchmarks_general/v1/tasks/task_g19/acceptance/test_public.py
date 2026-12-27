import csv
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def integers(values, size):
    assert isinstance(values, list) and len(values) == size
    assert all(type(v) is int for v in values)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"complete", "reconciled", "panels", "pooled_bp", "interpretation"}
    assert set(data["panels"]) == {"668", "669", "670"}
    assert data["interpretation"] in ("observed_only", "all_hours", "cause_known")
    integers(data["pooled_bp"], 3)
    for item in data["panels"].values():
        assert set(item) == {"controls", "span", "observed", "reference_pair", "change_bp", "rush_bp"}
        for key in ("observed", "reference_pair", "change_bp"):
            integers(item[key], 3)
        if item["rush_bp"] is not None:
            integers(item["rush_bp"], 3)
        integers(item["controls"], 2)
        integers(item["span"], 2)
    return data


def test_coverage_and_panels():
    data = read()
    with Path("acceptance/daily.csv").open(encoding="utf-8", newline="") as f:
        days = {int(row["instant"]) for row in csv.DictReader(f)}
    for key in ("complete", "reconciled"):
        ids = data[key]
        assert isinstance(ids, list) and all(type(n) is int for n in ids)
        assert ids == sorted(set(ids)) and set(ids) <= days
    for key, item in data["panels"].items():
        a, b = item["controls"]
        assert a < b < int(key) and {a, b} <= days
        first, last = item["span"]
        assert 0 <= first <= last <= 23
        assert (item["rush_bp"] is not None) == (first <= 7 and last >= 18)


def check_changes(observed, pair, bp):
    assert min(observed) >= 0 and min(pair) > 0
    assert observed[0] + observed[1] == observed[2]
    assert pair[0] + pair[1] == pair[2]
    for t, b, actual in zip(observed, pair, bp):
        change = Decimal(2 * t - b) * 10000 / b
        assert actual == change.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def test_rates_reconcile():
    data = read()
    panels = data["panels"].values()
    for row in panels:
        check_changes(row["observed"], row["reference_pair"], row["change_bp"])
    total = [sum(row["observed"][i] for row in panels) for i in range(3)]
    pair = [sum(row["reference_pair"][i] for row in panels) for i in range(3)]
    check_changes(total, pair, data["pooled_bp"])

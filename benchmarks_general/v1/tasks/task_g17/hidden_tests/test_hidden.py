import csv
import json
from collections import defaultdict
from pathlib import Path


def reports():
    with Path("allocations.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert rows
    return [(int(r["credit"]), int(r["sale"]), int(r["units"]), r["action"]) for r in rows]


def test_fifo_intersections():
    # 每笔销售对应一段累计供给区间。退货仅消耗当时已存在、未使用的供给。
    events = []
    for name in ("sales", "returns"):
        with Path("acceptance", name + ".csv").open(encoding="utf-8", newline="") as handle:
            for r in csv.DictReader(handle):
                group = r["client"], r["sku"], r["mGBP"]
                events.append((r["timestamp"], int(r["line"]), group, int(r["qty"])))
    supply, used = defaultdict(int), defaultdict(int)
    intervals = defaultdict(list)
    expected = []
    for _, line, key, qty in sorted(events):
        if qty > 0:
            intervals[key].append((line, supply[key], supply[key] + qty))
            supply[key] += qty
            continue
        lo = used[key]
        hi = min(supply[key], lo - qty)
        for sale, a, b in intervals[key]:
            overlap = min(hi, b) - max(lo, a)
            if overlap > 0:
                expected.append((line, sale, overlap))
        used[key] = hi
    assert [(c, s, n) for c, s, n, _ in reports() if s] == expected


def test_unallocated_causes():
    assert [(c, n, action) for c, s, n, action in reports() if not s] == [
        (18249, 10, "early"), (38938, 12, "early"), (110163, 4, "early"),
        (110167, 1, "early"), (140821, 4, "early"), (140825, 1, "early"),
        (140832, 4, "early"), (353014, 1, "price"), (353016, 7, "short"),
    ]


def test_totals_and_scope():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))
    assert data["evidence"] == "rule_only"
    assert data["totals"] == {
        "match": [78, 796900], "early": [36, 352600], "price": [1, 8500], "short": [7, 69650],
    }
    assert len(data["open"]) == 18 and [394990, 5] in data["open"]

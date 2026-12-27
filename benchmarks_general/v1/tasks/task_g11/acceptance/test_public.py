import csv
import json
from decimal import Decimal
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {"existing", "upgrade"}
    assert set(data["existing"]) == {"walls", "gap_mm"}
    assert set(data["upgrade"]) == {"walls", "add_mm", "total_mm"}
    return data


def test_inventory():
    with Path("acceptance/catalog.csv").open(encoding="utf-8", newline="") as source:
        heights = {r["id"]: Decimal(r["height_cm"]) * 10 for r in csv.DictReader(source)}
    for plan in read().values():
        walls = plan["walls"]
        assert set(walls) == {"A", "B", "C"}
        assert all(isinstance(ids, list) and len(ids) == 3 for ids in walls.values())
        assert sorted(k for group in walls.values() for k in group) == sorted(heights)
        for ids in walls.values():
            small, middle, tall = sorted(heights[k] for k in ids)
            assert small < 500 <= middle <= 900 < tall


def test_material_totals():
    data = read()
    bill = data["upgrade"]
    assert set(bill["add_mm"]) == {"A", "B", "C"}
    values = [data["existing"]["gap_mm"], bill["total_mm"], *bill["add_mm"].values()]
    assert all(type(v) is int and v >= 0 for v in values)
    assert sum(bill["add_mm"].values()) == bill["total_mm"]

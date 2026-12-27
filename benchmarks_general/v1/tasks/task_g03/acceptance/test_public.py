import csv
import json
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"mapping", "orders"}
    return data


def ids(name):
    with Path(f"acceptance/{name}.csv").open(encoding="utf-8-sig", newline="") as file:
        return {row["id"] for row in csv.DictReader(file)}


def test_mapping():
    rows = read()["mapping"]
    assert set(rows) == ids("proposals")
    editions = ids("editions")
    matched = []
    for item in rows.values():
        assert set(item) == {"edition", "history"}
        assert item["history"] in {"H1", "H2", "H3", "H4", "H5"}
        if item["edition"] is not None:
            assert item["edition"] in editions
            matched.append(item["edition"])
    assert len(matched) == len(set(matched))


def test_orders():
    orders = read()["orders"]
    assert set(orders) == set("ABCDE")
    editions = ids("editions")
    for key, count in zip("ABCDE", [4, 7, 7, 7, 7]):
        row = orders[key]
        assert set(row) == {"pull", "later", "absent"}
        assert all(isinstance(values, list) for values in row.values())
        values = row["pull"] + row["later"] + row["absent"]
        assert len(values) == len(set(values)) == count
        assert set(row["pull"]) <= editions
        assert set(values) <= ids("proposals") | editions

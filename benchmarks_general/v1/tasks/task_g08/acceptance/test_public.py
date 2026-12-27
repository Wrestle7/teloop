import csv
import json
import re
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"bill", "total"}
    return data


def test_slate():
    bill = form()["bill"]
    assert set(bill) == {f"A{i}" for i in range(1, 6)}
    assert {row["partner"] for row in bill.values()} == {f"B{i}" for i in range(1, 6)}
    assert all(set(row) == {"partner", "focus", "shared"} for row in bill.values())


def test_scope():
    data = form()
    assert type(data["total"]) is int and data["total"] > 0
    with Path("acceptance/academy89.csv").open(encoding="utf-8-sig", newline="") as file:
        known = {row["category"] for row in csv.DictReader(file)}
    count = 0
    for row in data["bill"].values():
        shared = row["shared"]
        assert isinstance(shared, list) and len(shared) == len(set(shared))
        assert row["focus"] in shared and set(shared) <= known
        count += len(shared)
    assert count == data["total"]


def test_programme():
    lines = [line.strip() for line in Path("brief.md").read_text(encoding="utf-8-sig").splitlines()
             if line.strip()]
    assert len(lines) == 6 and lines[0] == "# 五晚双片展"
    bill = form()["bill"]
    assert len(bill) == 5
    for idx, text in enumerate(lines[1:], start=1):
        row = bill[f"A{idx}"]
        prefix = f"[A{idx}+{row['partner']}] [{row['focus']}] "
        assert text.startswith(prefix) and re.search(r"[一-鿿]", text[len(prefix):])

import csv
import json
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"cases", "redirects", "return", "panels"}
    return data


def test_stock():
    data = read()
    with Path("acceptance/labels.csv").open(encoding="utf-8-sig", newline="") as file:
        stock = [row["id"] for row in csv.DictReader(file)]
    assert isinstance(data["cases"], list) and len(data["cases"]) == 5
    active = []
    for case in data["cases"]:
        assert set(case) == {"body", "inventory", "moons"}
        assert case["inventory"] in set("M1 M2 M3 M4 M5 M6".split())
        assert isinstance(case["moons"], list)
        active.extend([case["body"], *case["moons"]])
    assert isinstance(data["redirects"], dict) and isinstance(data["return"], list)
    assert sorted(active + list(data["redirects"]) + data["return"]) == sorted(stock)
    assert set(data["redirects"].values()) <= set(active)


def test_panels():
    data = read()
    assert set(data["panels"]) == set("JKS")
    bodies = {row["body"] for row in data["cases"]}
    prior = set()
    for key in "JKS":
        selected = data["panels"][key]
        assert isinstance(selected, list) and len(set(selected)) == len(selected)
        assert prior < set(selected) <= bodies
        prior = set(selected)

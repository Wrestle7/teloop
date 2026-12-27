import csv
import json
from datetime import datetime, timedelta
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def answer():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"cues", "seconds", "checks"}
    return data


def records():
    with Path("acceptance/flight.csv").open(encoding="utf-8-sig", newline="") as file:
        return {row["id"] for row in csv.DictReader(file)}


def test_captions():
    rows = answer()["cues"]
    assert isinstance(rows, list) and len(rows) == 8
    assert {row["slot"] for row in rows} == set("STEP BAG LAND END OTHER OPEN FLAG TV".split())
    ids = {row["source"] for row in rows}
    assert len(ids) == 8 and ids <= records()
    stamps = []
    for row in rows:
        assert set(row) == {"slot", "source", "gmt", "edt"}
        stamp = datetime.strptime(row["gmt"], "%Y-%m-%d %H:%M:%S")
        assert row["gmt"] == str(stamp)
        assert row["edt"] == str(stamp - timedelta(hours=4))
        stamps.append(stamp)
    assert stamps == sorted(set(stamps))


def test_review():
    data = answer()
    assert set(data["seconds"]) == {"descent_to_step", "solo", "greeting"}
    assert all(type(v) is int and v > 0 for v in data["seconds"].values())
    assert set(data["checks"]) == set("ABCDE")
    known = records() | {"N1", "N2", "N3", "N4", "N5"}
    for key, count in zip("ABCDE", [2, 2, 2, 1, 3]):
        item = data["checks"][key]
        assert set(item) == {"verdict", "cites"}
        assert item["verdict"] in {"keep", "fix", "hold"}
        cites = item["cites"]
        assert isinstance(cites, list) and len(set(cites)) == len(cites) == count
        assert set(cites) <= known

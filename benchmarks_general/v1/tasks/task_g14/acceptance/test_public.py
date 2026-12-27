import csv
import json
from datetime import datetime, timedelta
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {"drift", "excluded", "program", "recap"}
    assert all(isinstance(data[k], dict) for k in ("drift", "excluded", "program"))
    return data


def test_references():
    data = read()
    with Path("acceptance/century.csv").open(encoding="utf-8", newline="") as source:
        catalog = {r["id"] for r in csv.DictReader(source)}
    assert set(data["drift"]) <= catalog
    assert all(type(v) is int and v != 0 for v in data["drift"].values())
    selected, omitted = set(data["program"]), set(data["excluded"])
    assert selected | omitted == catalog and selected.isdisjoint(omitted)
    assert set(data["excluded"].values()) <= {"PARTIAL", "SHORT"}
    assert isinstance(data["recap"], list) and set(data["recap"]) <= selected
    assert len(data["recap"]) == len(set(data["recap"]))


def test_airtime_arithmetic():
    data = read()
    assert data["program"]
    for row in data["program"].values():
        assert set(row) == {"peak", "slot", "delay_s"}
        assert type(row["delay_s"]) is int and row["delay_s"] >= 0
        peak, slot = (datetime.fromisoformat(row[k]) for k in ("peak", "slot"))
        assert row["peak"] == peak.isoformat(" ") and row["slot"] == slot.isoformat(" ")
        assert slot.minute % 15 == slot.second == slot.microsecond == 0
        assert slot - peak == timedelta(seconds=row["delay_s"])

import csv
import json
import re
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"excluded", "counts", "shifts", "rounding_only", "coverage"}
    return data


def table(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        if path == "events.csv":
            assert reader.fieldnames == ["id", "local", "shift", "source", "mag", "magType"]
        return list(reader)


def facts():
    result = {}
    for group in ("region", "global"):
        for row in table(f"acceptance/event-{group}.csv"):
            result[row["id"]] = row
    return result


def test_events():
    records = table("events.csv")
    original = facts()
    assert records and len({r["id"] for r in records}) == len(records)
    assert records == sorted(records, key=lambda r: (r["local"], r["id"]))
    for row in records:
        assert None not in row and row["id"] in original
        assert row["source"] in {"R", "G", "GR"} and row["shift"] in {"A", "B"}
        assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}", row["local"])
        assert all(row[k] == original[row["id"]][k] for k in ("mag", "magType"))


def test_accounting():
    data = form()
    assert set(data["counts"]) == {"unique", "overlap", "raw_qualified"}
    assert all(type(n) is int and n >= 0 for n in data["counts"].values())
    assert set(data["excluded"]) == {"outside", "time", "low"}
    assert all(isinstance(group, list) for group in data["excluded"].values())
    removed = [i for group in data["excluded"].values() for i in group]
    assert sorted(removed + [r["id"] for r in table("events.csv")]) == sorted(facts())
    extra = data["rounding_only"]
    assert isinstance(extra, list) and len(set(extra)) == len(extra) and set(extra) <= set(removed)
    assert set(data["coverage"]) == {"whole45", "whole43", "late43", "late40"}
    assert set(data["coverage"].values()) <= {"covered", "gap"}


def test_shifts():
    shifts = form()["shifts"]
    assert set(shifts) == {"A", "B"}
    for key, row in shifts.items():
        assert set(row) == {"count", "peak", "types"}
        ids = {r["id"] for r in table("events.csv") if r["shift"] == key}
        assert row["peak"] in ids and type(row["count"]) is int and row["count"] == len(ids)
        assert isinstance(row["types"], dict) and all(type(n) is int and n > 0 for n in row["types"].values())
        assert row["count"] == sum(row["types"].values())

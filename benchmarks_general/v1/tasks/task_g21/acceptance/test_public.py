import csv
import json
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"states", "airports", "ranks", "cancellation_proof"}
    return data


def flights():
    with Path("acceptance/flights-0.csv").open(encoding="utf-8-sig", newline="") as file:
        return {r["rownames"]: r for r in csv.DictReader(file)}


def test_summary():
    data = form()
    airports = {row["origin"] for row in flights().values()}
    assert set(data["airports"]) == airports
    assert set(data["ranks"]) == {"reported", "scheduled"}
    for order in data["ranks"].values():
        assert isinstance(order, list) and sorted(order) == sorted(airports)
    keys = {"planned", "measured", "on_time", "reported_bp", "lower_bp", "upper_bp"}
    for item in data["airports"].values():
        assert set(item) == keys | {"to_beat_lga"}
        assert all(type(item[k]) is int for k in keys)
        assert 0 <= item["on_time"] <= item["measured"] <= item["planned"]
        assert 0 <= item["lower_bp"] <= item["reported_bp"] <= item["upper_bp"] <= 10000
        threshold = item["to_beat_lga"]
        assert threshold is None or (type(threshold) is int and threshold >= 0)


def test_partition():
    data = form()
    states = data["states"]
    assert set(states) == {"no_departure", "no_arrival", "no_delay", "reported"}
    assert all(isinstance(ids, list) for ids in states.values())
    assert sorted(key for ids in states.values() for key in ids) == sorted(flights())
    assert data["cancellation_proof"] in {"confirmed", "contradicted", "unknown"}


def test_queue():
    with Path("review.csv").open(encoding="utf-8-sig", newline="") as file:
        table = csv.DictReader(file)
        assert table.fieldnames == ["row", "origin", "carrier", "flight", "action"]
        rows = list(table)
    source = flights()
    assert rows and len(rows) == len({r["row"] for r in rows})
    for row in rows:
        assert None not in row and row["row"] in source
        assert all(row[k] == source[row["row"]][k] for k in ("origin", "carrier", "flight"))
        assert row["action"] in {"check_departure", "check_arrival", "check_delay", "keep_reported"}

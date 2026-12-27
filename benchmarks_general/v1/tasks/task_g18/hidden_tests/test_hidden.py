import csv
import json
from collections import defaultdict
from pathlib import Path


def periods():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))
    with Path("acceptance/items.csv").open(encoding="utf-8", newline="") as f:
        source = sorted(csv.DictReader(f), key=lambda r: (r["timestamp"], int(r["line"])))
    for date in ("2011-06-14", "2011-12-09"):
        yield data[date], [r for r in source if r["timestamp"][:10] <= date]


def test_latest_and_retired():
    for version, rows in periods():
        last = {r["sku"]: r for r in rows}
        assert version["current"] == {sku: int(row["line"]) for sku, row in last.items()}
        names = defaultdict(list)
        for r in rows:
            names[r["label"]].append(r)
        for key, live in (("keep", True), ("alias", False)):
            expected = []
            for label, events in names.items():
                codes = {r["sku"] for r in events}
                if len(codes) == 1 and (last[events[0]["sku"]]["label"] == label) == live:
                    expected.append(int(events[0]["line"]))
            assert version[key] == expected


def test_historical_ambiguity():
    for version, rows in periods():
        first = defaultdict(dict)
        for row in rows:
            first[row["label"]].setdefault(row["sku"], int(row["line"]))
        assert version["review"] == [
            [by_code[k] for k in sorted(by_code)] for by_code in first.values() if len(by_code) > 1
        ]


def test_invoice_and_exposure():
    (summer, _), (winter, _) = periods()
    assert summer["conflicts"] == [[171348, 171349]]
    assert winter["conflicts"] == [[171348, 171349], [541636, 541684, 541685]]
    assert summer["exposure"] == [69, 229570]
    assert winter["exposure"] == [116, 338920]

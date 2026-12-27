import csv
import json
from datetime import date
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"nobel", "translations", "proofs"}
    return data


def test_indexes():
    data = form()
    assert set(data["nobel"]) == {"Tokarczuk", "Handke"}
    for item in data["nobel"].values():
        assert set(item) == {"year", "announced", "award_record", "event_record"}
        assert type(item["year"]) is int
        assert date.fromisoformat(item["announced"]).isoformat() == item["announced"]
    assert set(data["translations"]) == {"Croft", "Lloyd-Jones"}
    with Path("acceptance/library.csv").open(encoding="utf-8-sig", newline="") as file:
        ids = {row["id"] for row in csv.DictReader(file)}
    books = []
    for entries in data["translations"].values():
        assert isinstance(entries, list) and entries
        assert entries == sorted(entries, key=lambda row: row["published"])
        for row in entries:
            assert set(row) == {"book", "published", "year", "result"}
            assert type(row["year"]) is int and row["result"] in {"winner", "shortlist"}
            assert date.fromisoformat(row["published"]).isoformat() == row["published"]
            books.append(row["book"])
    assert sorted(books) == sorted(ids)


def test_proof_sheet():
    sheet = form()["proofs"]
    assert set(sheet) == set("ABCDEFGH")
    records = set("N1 N2 M1 M2 M3 M4 M5 M6 B1 B2 B3".split())
    for row in sheet.values():
        assert set(row) == {"action", "cites"}
        assert row["action"] in set("keep refresh query split date credit rank".split())
        refs = row["cites"]
        assert isinstance(refs, list) and refs
        assert len(set(refs)) == len(refs) and set(refs) <= records

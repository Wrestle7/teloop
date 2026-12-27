import csv
import json
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def source(file, key):
    with Path("acceptance", file).open(encoding="utf-8", newline="") as f:
        return {r[key]: r for r in csv.DictReader(f)}


def read():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {"roster", "outsourced", "late", "breaks", "windows"}
    return data


def test_roster_and_invoice():
    data = read()
    crews, matches = source("desks.csv", "desk"), source("fixtures.csv", "id")
    roster = data["roster"]
    assert isinstance(roster, dict) and roster.keys() == matches.keys()
    for key, crew in roster.items():
        assert isinstance(crew, list) and len(crew) == 2
        for code, role in zip(crew, ("host", "review")):
            if code != "Z":
                assert code in crews and role in crews[code]["roles"].split()
                assert key not in crews[code]["unavailable"].split()
    assert type(data["outsourced"]) is int and type(data["late"]) is int
    assert data["outsourced"] == sum(r.count("Z") for r in roster.values())
    assert data["late"] == sum(r.count("Z") for k, r in roster.items() if matches[k]["kickoff"] == "21:00")


def test_evidence_links():
    data = read()
    matches = source("fixtures.csv", "id")
    assert isinstance(data["windows"], list) and len(data["windows"]) == 2
    for row in data["windows"]:
        assert set(row) == {"matches", "need", "regular_cap", "shortfall"}
        assert isinstance(row["matches"], list) and set(row["matches"]) <= matches.keys()
        assert all(type(row[k]) is int and row[k] >= 0 for k in ("need", "regular_cap", "shortfall"))
        assert row["shortfall"] == max(0, row["need"] - row["regular_cap"])
    assert isinstance(data["breaks"], list)
    for entry in data["breaks"]:
        assert isinstance(entry, list) and len(entry) == 4
        code, first, second, rest = entry
        assert code in source("desks.csv", "desk") and first != second
        assert code in data["roster"][first] and code in data["roster"][second]
        assert type(rest) is int and rest >= 0

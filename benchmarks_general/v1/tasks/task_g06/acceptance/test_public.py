import csv
import json
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"parties", "changes", "successors", "totals"}
    return data


def test_parties():
    groups = form()["parties"]
    assert set(groups) == {"new", "existing", "not_added", "mixed"}
    assert all(isinstance(group, list) for group in groups.values())
    unique_parties = groups["new"] + groups["existing"] + groups["not_added"]
    assert sorted(unique_parties) == sorted("BA CZ FR IT ME MK PL RS SK CH".split())
    assert len(groups["mixed"]) == len(set(groups["mixed"]))
    assert set(groups["mixed"]) <= set(unique_parties)


def test_site_ledger():
    data = form()
    with Path("acceptance/sites.csv").open(encoding="utf-8-sig", newline="") as file:
        sites = [row["id"] for row in csv.DictReader(file)]
    assert set(data["changes"]) == set("add reshape defer enlarge merge".split())
    used = []
    for change in data["changes"].values():
        assert set(change) == {"source", "ids"} and isinstance(change["ids"], list)
        assert change["source"] in set("D3 D4 D5 D6 E1 E2 E3".split())
        used.extend(change["ids"])
    assert sorted(used) == sorted(sites)
    expected = data["changes"]["enlarge"]["ids"] + data["changes"]["merge"]["ids"]
    assert sorted(data["successors"]) == sorted(expected)
    assert set(data["successors"].values()) <= {"DL", "PN"}
    assert set(data["totals"]) == {"2021", "2023"}
    for row in data["totals"].values():
        assert set(row) == {"countries", "parts", "cites"}
        assert type(row["countries"]) is int and type(row["parts"]) is int
        assert isinstance(row["cites"], list) and len(set(row["cites"])) == len(row["cites"])

import csv
import json
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"requests", "audit", "rights"}
    return data


def records(name):
    with Path(f"acceptance/{name}.csv").open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def test_matches():
    entries = form()["requests"]
    assert set(entries) == {row["request"] for row in records("requests")}
    objects = {r["objectID"] for r in records("objects")}
    for item in entries.values():
        assert set(item) == {"candidates", "action"}
        ids = item["candidates"]
        assert isinstance(ids, list) and len(set(ids)) == len(ids) and set(ids) <= objects
        if len(ids) == 1:
            assert item["action"] in {"refresh", "complete", "verify", "supplement", "ready"}
        else:
            assert item["action"] == ("clarify" if ids else "none")


def test_audit():
    data = form()
    assert set(data["audit"]) == {"title", "with_artist", "with_years", "objects"}
    assert all(type(v) is int and 0 < v <= 20 for v in data["audit"].values())
    assert data["rights"] in {"prohibited", "permitted", "unresolved"}


def test_contacts():
    with Path("followup.csv").open(encoding="utf-8-sig", newline="") as file:
        table = csv.DictReader(file)
        assert table.fieldnames == ["request", "objectID", "accessionNumber", "department", "action"]
        rows = list(table)
    assert rows, "需要填写本期联络清单"
    requests = form()["requests"]
    expected = sorted(k for k, v in requests.items()
                      if len(v["candidates"]) == 1 and v["action"] != "ready")
    assert [row["request"] for row in rows] == expected
    for row in rows:
        assert None not in row and all(row.values())
        item = requests[row["request"]]
        assert [row["objectID"]] == item["candidates"] and row["action"] == item["action"]

import csv
import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_full_candidate_lists():
    items = read()["requests"]
    expected = [
        "260051 267643 286644 286677 437137 438008 899646", "437137 438008",
        "438008", "437137", "8654 8656", "8654", "286677", "287906",
        "899646", "", "73146", "13662", "17455", "544047",
    ]
    assert len(items) == len(expected), "每张选件单都要报告候选集合"
    for i, ids in enumerate(expected, start=1):
        assert set(items[f"Q{i:02d}"]["candidates"]) == set(ids.split())


def test_routing_priority_and_rights():
    data = read()
    items = data["requests"]
    assert len(items) == 14, "需逐单列明处置动作"
    assert [items[k]["action"] for k in sorted(items)] == [
        "clarify", "clarify", "refresh", "verify", "clarify", "ready", "ready",
        "supplement", "complete", "none", "complete", "verify", "ready", "refresh",
    ]
    assert data["rights"] == "unresolved"


def test_deduplication_counts():
    assert read()["audit"] == {"title": 14, "with_artist": 18, "with_years": 19, "objects": 20}


def test_full_accessions_and_departments():
    with Path("followup.csv").open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [(row["request"], row["accessionNumber"], row["department"]) for row in rows] == [
        ("Q03", "1998.325.2", "European Paintings"), ("Q04", "1983.532", "European Paintings"),
        ("Q08", "2005.100.382 (16a, b)", "Photographs"), ("Q09", "2024.73", "The American Wing"),
        ("Q11", "2006.73.2", "Asian Art"), ("Q12", "X.447a", "The American Wing"),
        ("Q14", "17.190.1966", "Egyptian Art"),
    ]

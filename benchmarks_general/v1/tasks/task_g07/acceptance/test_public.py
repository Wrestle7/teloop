import csv
import json
import re
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"table", "traces"}
    return data


def games():
    with Path("acceptance/matches.csv").open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def test_tables():
    groups = form()["table"]
    assert set(groups) == {"B", "H"}
    for group, rows in groups.items():
        assert isinstance(rows, list) and len(rows) == 4
        teams = {r[side] for r in games() if r["stage"] == group for side in ("first", "second")}
        assert {r["team"] for r in rows} == teams
        for row in rows:
            assert set(row) == {"team", "pts", "gf", "ga", "gd"}
            assert all(type(row[k]) is int for k in ("pts", "gf", "ga", "gd"))
            assert row["gd"] == row["gf"] - row["ga"]
        assert sum(row["gd"] for row in rows) == 0


def test_traces():
    traces = form()["traces"]
    assert set(traces) == {"B", "H"}
    for group, item in traces.items():
        assert set(item) == {"pair", "steps", "meeting", "evidence"}
        assert isinstance(item["pair"], list) and len(set(item["pair"])) == len(item["pair"]) == 2
        entries = item["steps"]
        assert isinstance(entries, list) and entries and len(entries) <= 7
        for idx, step in enumerate(entries):
            assert isinstance(step, list) and len(step) == 3 and step[0] == "ABCDEFG"[idx]
            assert all(type(v) is int for v in step[1:])
        assert all(step[1] == step[2] for step in entries[:-1])
        assert entries[-1][1] > entries[-1][2]
        valid = {r["id"] for r in games() if r["stage"] == group} | {"P"}
        refs = item["evidence"]
        assert isinstance(refs, list) and len(set(refs)) == len(refs)
        assert set(refs) <= valid and item["meeting"] in refs


def test_column():
    text = Path("brief.md").read_text(encoding="utf-8-sig").strip()
    assert text.startswith("# 同分时，谁排在前面？")
    sections = re.split(r"^## ([BH]) 组[ \t]*$", text, flags=re.MULTILINE)
    assert sections[1::2] == ["B", "H"]
    traces = form()["traces"]
    assert set(traces) == {"B", "H"}
    for group, body in zip(sections[1::2], sections[2::2]):
        item = traces[group]
        assert re.search(r"[一-鿿]", body)
        criterion, left, right = item["steps"][-1]
        first, second = item["pair"]
        expected = [criterion, item["meeting"], f"{first}={left}", f"{second}={right}"]
        if criterion == "G":
            expected.append("P")
        marks = re.findall(r"\[([^\]]+)\]", body)
        assert sorted(mark.replace("−", "-") for mark in marks) == sorted(expected)

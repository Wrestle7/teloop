import csv
import json
import re
from datetime import datetime
from pathlib import Path


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"rows", "window", "correct"}
    return data


def test_audit():
    data = form()
    with Path("acceptance/checks.csv").open(encoding="utf-8-sig", newline="") as file:
        times = {row["id"]: row["utc"] for row in csv.DictReader(file)}
    assert set(data["rows"]) == set(times)
    for row in data["rows"].values():
        assert set(row) == {"release", "then", "reprint"}
        assert row["release"] in {"2023a", "2023b", "2023c"}
        for key in ("then", "reprint"):
            assert str(datetime.strptime(row[key], "%Y-%m-%d %H:%M:%S")) == row[key]
    assert set(data["window"]) == {"start", "end"}
    assert data["window"]["start"] < data["window"]["end"]
    for value in data["window"].values():
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value)
    assert data["correct"] == [key for key in sorted(times, key=times.get)
                               if data["rows"][key]["then"] != data["rows"][key]["reprint"]]


def test_brief():
    lines = [line.strip() for line in Path("brief.md").read_text(encoding="utf-8-sig").splitlines()
             if line.strip()]
    assert len(lines) == 5 and lines[0] == "# 贝鲁特时间勘误简报"
    body = {}
    for key, line in zip(("版本", "窗口", "勘误", "现场"), lines[1:]):
        assert line.startswith(f"**{key}** ")
        body[key] = line[7:]
        assert re.search(r"[一-鿿]", body[key])
    data = form()
    refs = {key: re.findall(r"\[([^\]]+)\]", line) for key, line in body.items()}
    assert sorted(refs["版本"]) == ["A", "B", "C"] and not refs["窗口"]
    assert sorted(refs["现场"]) == ["F1", "F2"]
    assert refs["勘误"].count("N") == 1
    assert [ref for ref in refs["勘误"] if ref != "N"] == data["correct"]
    stamps = re.findall(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", body["窗口"])
    assert stamps == [data["window"]["start"], data["window"]["end"]]

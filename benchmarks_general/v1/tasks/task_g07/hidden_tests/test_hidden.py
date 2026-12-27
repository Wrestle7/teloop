import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_official_tables():
    expected = {
        "B": [("ESP", 5, 6, 5, 1), ("POR", 5, 5, 4, 1), ("IRN", 4, 2, 2, 0), ("MAR", 1, 2, 4, -2)],
        "H": [("COL", 6, 5, 2, 3), ("JPN", 4, 4, 4, 0), ("SEN", 4, 4, 4, 0), ("POL", 3, 2, 5, -3)],
    }
    for group, rows in read()["table"].items():
        assert [(r["team"], r["pts"], r["gf"], r["ga"], r["gd"]) for r in rows] == expected[group]


def test_group_b_stops_before_head_to_head():
    traces = read()["traces"]
    assert "B" in traces, "B 组需要给出逐项比较记录"
    assert traces["B"]["pair"] == ["ESP", "POR"]
    assert traces["B"]["steps"] == [["A", 5, 5], ["B", 1, 1], ["C", 6, 5]]


def test_group_h_uses_correct_scope_and_sign():
    traces = read()["traces"]
    assert "H" in traces, "H 组需要给出逐项比较记录"
    assert traces["H"]["pair"] == ["JPN", "SEN"]
    assert traces["H"]["steps"] == [
        ["A", 4, 4], ["B", 0, 0], ["C", 4, 4], ["D", 1, 1],
        ["E", 0, 0], ["F", 2, 2], ["G", -4, -6],
    ]


def test_proof_excludes_unrelated_games():
    traces = read()["traces"]
    assert set(traces) == {"B", "H"}, "两组的证据都需要归档"
    assert traces["B"]["meeting"] == "M03" and traces["H"]["meeting"] == "M32"
    assert set(traces["B"]["evidence"]) == {"M03", "M19", "M20", "M35", "M36"}
    assert set(traces["H"]["evidence"]) == {"M15", "M16", "M32", "M47", "M48", "P"}

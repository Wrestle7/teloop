import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_cabinet_and_citations():
    rows = read()["cases"]
    assert [row["body"] for row in rows] == ["L10", "L13", "L07", "L19", "L02"]
    assert [row["inventory"] for row in rows] == ["M3", "M5", "M6", "M1", "M4"]


def test_satellite_parents():
    actual = {row["body"]: set(row["moons"]) for row in read()["cases"]}
    assert actual == {"L10": set(), "L13": {"L05", "L09", "L12", "L14", "L18"},
                      "L07": {"L01", "L20"}, "L19": {"L11"}, "L02": {"L17"}}


def test_redirect_targets_and_returns():
    assert read()["redirects"] == {"L03": "L11", "L04": "L07", "L06": "L19",
                                   "L08": "L20", "L15": "L19", "L16": "L19"}
    assert set(read()["return"]) == {"L21", "L22"}


def test_historical_membership_and_distance():
    assert read()["panels"] == {
        "J": ["L13", "L02"],
        "K": ["L13", "L19", "L02"],
        "S": ["L13", "L07", "L19", "L02"],
    }

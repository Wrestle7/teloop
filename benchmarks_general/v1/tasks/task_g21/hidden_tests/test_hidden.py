import csv
import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_reporting_states_and_evidence_limit():
    data = read()
    states = data["states"]
    assert set(states["no_departure"]) == set("95953 95964 95969 95973 95975 95976 95981 96054".split())
    assert states["no_arrival"] == ["95882"] and states["no_delay"] == ["95944"]
    assert len(states["reported"]) == 17 and "95946" in states["reported"]
    assert data["cancellation_proof"] == "unknown"


def test_denominators_and_bounds():
    table = read()["airports"]
    assert set(table) == {"EWR", "JFK", "LGA"}, "三座机场要独立核算"
    fields = "planned measured on_time reported_bp lower_bp upper_bp to_beat_lga".split()
    assert {k: tuple(v[f] for f in fields) for k, v in table.items()} == {
        "EWR": (8, 5, 2, 4000, 2500, 6250, 1),
        "JFK": (16, 9, 2, 2222, 1250, 5625, 4),
        "LGA": (3, 3, 1, 3333, 3333, 3333, None),
    }


def test_two_rankings():
    assert read()["ranks"] == {"reported": ["EWR", "LGA", "JFK"], "scheduled": ["LGA", "EWR", "JFK"]}


def test_dispatch_order_and_action():
    with Path("review.csv").open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["row"] for row in rows] == "95981 95882 95953 95975 95964 95976 96054 95969 95973 95944 95946".split()
    assert [row["action"] for row in rows] == (
        ["check_departure", "check_arrival"] + ["check_departure"] * 7 + ["check_delay", "keep_reported"]
    )

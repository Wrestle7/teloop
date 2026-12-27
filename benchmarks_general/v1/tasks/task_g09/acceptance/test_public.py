import csv
import json
from collections import Counter
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def index(name):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as source:
        return {r["id"]: r for r in csv.DictReader(source)}


def plans():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"), object_pairs_hook=unique)
    assert set(data) == {"normal", "restricted"}
    for scenario, by_time in data.items():
        assert set(by_time) == {"12:05", "13:05", "14:05"}
        for plan in by_time.values():
            if plan is not None:
                assert set(plan) == {"sessions", "points"}
                assert isinstance(plan["sessions"], list) and plan["sessions"]
                yield scenario, plan


def test_slots_and_points():
    scores = index("brief.csv")
    entries = list(plans())
    assert entries
    for _, plan in entries:
        ids = plan["sessions"]
        assert len(ids) == len(set(ids)) and set(ids) <= scores.keys()
        assert type(plan["points"]) is int
        assert plan["points"] == sum(int(scores[k]["points"]) for k in ids)


def test_desks_and_rooms():
    talks, brief = index("programme.csv"), index("brief.csv")
    entries = list(plans())
    assert entries
    for scenario, plan in entries:
        ids = plan["sessions"]
        assert scenario == "normal" or "J18" not in ids
        assert Counter(talks[k]["room"] for k in ids) >= Counter({"Janson": 2, "K.1.105": 2})
        assert Counter(brief[k]["desk"] for k in ids) >= Counter(P=1, R=2, A=1, D=2)

import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_release_instants():
    rows = read()["rows"]
    assert set(rows) == {f"Q{i}" for i in range(1, 9)}, "每个核对时点都要查当时版本"
    assert [rows[f"Q{i}"]["release"] for i in range(1, 9)] == [
        "2023a", "2023b", "2023b", "2023b", "2023c", "2023c", "2023c", "2023c",
    ]


def test_local_clock_and_reprint():
    rows = read()["rows"]
    assert set(rows) == {f"Q{i}" for i in range(1, 9)}, "核对时点没有全部重排"
    stable = {"Q1": "03-24 04:50:37", "Q2": "03-25 23:59:59", "Q5": "03-28 22:42:14",
              "Q6": "03-30 01:00:00", "Q7": "04-21 00:59:59", "Q8": "04-21 01:00:00"}
    for key, local in stable.items():
        assert rows[key]["then"] == rows[key]["reprint"] == "2023-" + local
    for key, then, later in [("Q3", "03-26 00:00:00", "03-26 01:00:00"),
                             ("Q4", "03-28 21:42:13", "03-28 22:42:13")]:
        assert (rows[key]["then"], rows[key]["reprint"]) == ("2023-" + then, "2023-" + later)


def test_disagreement_is_not_deployment_interval():
    assert read()["window"] == {"start": "2023-03-25T22:00:00Z", "end": "2023-04-20T22:00:00Z"}
    assert read()["correct"] == ["Q3", "Q4"]

import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_timeline_matches_published_gmt_column():
    expected = [
        ("LAND", "T11", "20 20:17:39"), ("OPEN", "T14", "21 02:39:33"),
        ("TV", "T03", "21 02:54:00"), ("STEP", "T19", "21 02:56:15"),
        ("BAG", "T09", "21 03:09:08"), ("OTHER", "T18", "21 03:15:16"),
        ("FLAG", "T21", "21 03:41:43"), ("END", "T05", "21 03:50:21"),
    ]
    assert [(r["slot"], r["source"], r["gmt"]) for r in read()["cues"]] == [
        (key, source, "1969-07-" + time) for key, source, time in expected
    ]


def test_elapsed_intervals():
    assert read()["seconds"] == {"descent_to_step": 23916, "solo": 1141, "greeting": 111}


def test_editorial_decisions():
    checks = read()["checks"]
    assert set(checks) == set("ABCDE"), "五句旁白都要审核"
    assert [checks[k]["verdict"] for k in "ABCDE"] == ["keep", "keep", "fix", "hold", "keep"]


def test_citations_match_subjects():
    expected = {"A": {"N3", "T11"}, "B": {"N4", "T19"}, "C": {"T09", "T18"},
                "D": {"N4"}, "E": {"T14", "T03", "T19"}}
    assert {key: set(item["cites"]) for key, item in read()["checks"].items()} == expected

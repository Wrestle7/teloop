import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_two_award_years_one_announcement():
    awards = read()["nobel"]
    assert set(awards) == {"Tokarczuk", "Handke"}, "需分别登记两位作家"
    for name, year, source in [("Tokarczuk", 2018, "N1"), ("Handke", 2019, "N2")]:
        entry = awards[name]
        assert (entry["year"], entry["award_record"]) == (year, source)
        assert (entry["announced"], entry["event_record"]) == ("2019-10-10", "M1")


def test_edition_credits():
    index = read()["translations"]
    assert [r["book"] for r in index["Croft"]] == ["B3", "B1"]
    assert [r["book"] for r in index["Lloyd-Jones"]] == ["B2"]
    assert {r["book"]: (r["published"], r["year"], r["result"])
            for items in index.values() for r in items} == {
        "B1": ("2021-11-15", 2022, "shortlist"),
        "B2": ("2018-09-12", 2019, "shortlist"),
        "B3": ("2017-05-17", 2018, "winner"),
    }


def test_temporal_and_attribution_errors():
    sheet = read()["proofs"]
    assert set(sheet) == set("ABCDEFGH"), "每条校样都需编辑处理意见"
    assert [sheet[k]["action"] for k in "ABCDEFGH"] == [
        "split", "keep", "refresh", "date", "keep", "credit", "query", "rank",
    ]


def test_supporting_material():
    sheet = read()["proofs"]
    assert set(sheet) == set("ABCDEFGH"), "每条校样都要给出直接证据"
    expected = ["N1 N2 M1", "M1", "M4 B1", "B3", "B3 B1", "B2 B1", "B1 B2 B3", "B2"]
    for key, ids in zip("ABCDEFGH", expected):
        assert set(sheet[key]["cites"]) == set(ids.split())

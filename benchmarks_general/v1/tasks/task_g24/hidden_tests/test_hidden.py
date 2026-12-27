import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_population_weighted_results():
    data = read()["sample"]
    assert set(data) == {"2018", "2023"}, "两个年份都需要汇总"
    for year, expected in [("2018", (377353752, 5682, 4527, 162944022)),
                           ("2023", (419899464, 6250, 5158, 157465749))]:
        stats = data[year]
        assert tuple(stats[k] for k in ("population", "weighted_bp", "mean_bp", "unserved")) == expected


def test_country_totals_and_direction():
    data = read()
    assert data["unserved"] == {
        "AGO": [17119544, 17970704], "BDI": [10732799, 12101474],
        "BFA": [17495175, 18029183], "KEN": [19480358, 13170683],
        "NGA": [89148358, 88418583], "ZAF": [8967789, 7775123],
    }
    assert set(data["checks"]["both_up"]) == {"AGO", "BDI", "BFA"}


def test_gaps_use_rural_share():
    assert read()["gap_bp"] == {
        "AGO": [21, None], "BDI": [272, 547], "BFA": [None, -286],
        "KEN": [158, 59], "NGA": [398, 409], "ZAF": [-25, 757],
    }


def test_missing_is_not_a_zero():
    checks = read()["checks"]
    assert set(checks["missing"]) == {"BFA-2018", "AGO-2023"}
    assert set(checks["review"]) == {"BDI-2023", "NGA-2018", "NGA-2023", "ZAF-2023"}

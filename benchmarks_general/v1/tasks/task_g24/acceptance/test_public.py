import json
import re
from pathlib import Path


COUNTRIES = set("AGO BDI BFA KEN NGA ZAF".split())


def unique(items):
    assert len(dict(items)) == len(items)
    return dict(items)


def form():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"sample", "unserved", "gap_bp", "checks"}
    return data


def test_summary():
    data = form()
    assert set(data["sample"]) == {"2018", "2023"}
    for stats in data["sample"].values():
        assert set(stats) == {"population", "weighted_bp", "mean_bp", "unserved"}
        assert all(type(x) is int for x in stats.values())
        assert all(0 <= stats[field] <= 10000 for field in ("weighted_bp", "mean_bp"))
        assert 0 <= stats["unserved"] <= stats["population"]
    assert set(data["unserved"]) == COUNTRIES
    for pair in data["unserved"].values():
        assert isinstance(pair, list) and len(pair) == 2
        assert all(type(value) is int and value >= 0 for value in pair)


def test_reconciliation():
    data = form()
    assert set(data["gap_bp"]) == COUNTRIES
    for pair in data["gap_bp"].values():
        assert isinstance(pair, list) and len(pair) == 2
        assert all(value is None or type(value) is int for value in pair)
    checks = data["checks"]
    assert set(checks) == {"missing", "review", "both_up"}
    labels = {f"{c}-{y}" for c in COUNTRIES for y in (2018, 2023)}
    for key, values in checks.items():
        assert isinstance(values, list) and len(values) == len(set(values))
        assert set(values) <= (COUNTRIES if key == "both_up" else labels)
    assert set(checks["missing"]).isdisjoint(checks["review"])


def test_brief():
    lines = [s.strip() for s in Path("brief.md").read_text(encoding="utf-8-sig").splitlines() if s.strip()]
    assert len(lines) == 5 and lines[0] == "# 六国通电覆盖观察"
    assert lines[-1] == "来源　世界银行 WDI，CC BY 4.0，六国节选及编辑部估算"
    for heading, line in zip(("样本", "人数", "校核"), lines[1:4]):
        assert line.startswith(f"**{heading}** ") and re.search(r"[一-鿿]", line[7:])
    data = form()
    assert set(data["sample"]) == {"2018", "2023"} and "BDI" in data["unserved"]
    rates = [data["sample"][year]["weighted_bp"] for year in ("2018", "2023")]
    assert re.findall(r"\d{4}", lines[1]) == ["2018", "2023"]
    assert re.findall(r"\d+(?:\.\d+)?%", lines[1]) == [f"{v//100}.{v%100:02d}%" for v in rates]
    assert re.findall(r"\[([^\]]+)\]", lines[2]) == ["BDI-2018", "BDI-2023"]
    assert re.findall(r"[0-9][0-9,]*人", lines[2]) == [f"{v:,}人" for v in data["unserved"]["BDI"]]
    assert sorted(re.findall(r"\[([^\]]+)\]", lines[3])) == sorted(data["checks"]["missing"])

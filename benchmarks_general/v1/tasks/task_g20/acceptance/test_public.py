import csv
import json
import re
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def read():
    obj = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(obj) == {"departments", "raw", "standard", "equal", "omit", "changed", "largest", "claims"}
    assert set(obj["departments"]) == set(obj["omit"]) == set("ABCDEF")
    assert obj["largest"] in set("ABCDEF")
    assert all(type(n) is int and abs(n) <= 10000 for n in obj["omit"].values())
    for row in [obj["raw"], obj["standard"], obj["equal"]]:
        assert isinstance(row, list) and len(row) == 3 and all(type(n) is int for n in row)
    return obj


def rate(row):
    m, f, diff = row
    assert 0 <= m <= 10000 and 0 <= f <= 10000 and abs(diff) <= 10000
    assert abs(f - m - diff) <= 1


def test_rates_and_denominators():
    data = read()
    with Path("acceptance/counts.csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    for department, row in data["departments"].items():
        assert isinstance(row, list) and len(row) == 5 and all(type(v) is int for v in row)
        assert row[:2] == [
            sum(int(r["Freq"]) for r in rows if r["Dept"] == department and r["Gender"] == group)
            for group in ("Male", "Female")
        ]
        rate(row[2:])
    for key in ("raw", "standard", "equal"):
        rate(data[key])


def test_sensitivity():
    data = read()
    answers = data["claims"]
    assert set(answers) == {"opposite", "all_depts", "all_campus", "caused"}
    assert all(value in {"yes", "no", "unknown"} for value in answers.values())
    gap = data["standard"][2]
    omitted = data["omit"]
    assert data["largest"] == min(omitted, key=lambda d: (-abs(gap - omitted[d]), d))
    assert data["changed"] == sorted(
        d for d, v in omitted.items() if (v < 0, v > 0) != (gap < 0, gap > 0)
    )


def test_newsroom_copy():
    data = read()
    lines = [s.strip() for s in Path("brief.md").read_text(encoding="utf-8-sig").splitlines() if s.strip()]
    assert len(lines) == 5 and lines[0] == "# 1973 年伯克利六系研究生录取核读"
    raw, std, equal = [data[key][2] / 100 for key in ("raw", "standard", "equal")]
    assert lines[1] == (f"**女性减男性** 合并 {raw:+.2f} 个百分点，统一构成 {std:+.2f} 个百分点，"
                        f"院系等权 {equal:+.2f} 个百分点。")
    d = data["largest"]
    gap = data["omit"][d] / 100
    assert lines[2] == f"**敏感性** 剔除 {d} 系后，统一构成差为 {gap:+.2f} 个百分点。"
    for line, name in zip(lines[3:], ["改稿建议", "范围与局限"]):
        prefix = f"**{name}** "
        assert line.startswith(prefix) and "[待核读]" not in line
        assert re.search("[一-鿿]", line[len(prefix):])

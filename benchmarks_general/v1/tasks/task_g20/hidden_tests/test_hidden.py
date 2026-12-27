import csv
import json
from fractions import Fraction
from pathlib import Path


def answer():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def bp(rate):
    return (1 if rate >= 0 else -1) * int(10000 * abs(rate) + Fraction(1, 2))


def triple(male, female):
    return [bp(male), bp(female), bp(female - male)]


def counts():
    with Path("acceptance/counts.csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    return {(r["Dept"], r["Gender"], r["Admit"]): int(r["Freq"]) for r in rows}


def test_strata_and_combined():
    all_counts, report = counts(), answer()
    groups = ("Male", "Female")
    for dept in "ABCDEF":
        totals = [sum(all_counts[dept, g, role] for role in ("Admitted", "Rejected")) for g in groups]
        rates = [Fraction(all_counts[dept, g, "Admitted"], n) for g, n in zip(groups, totals)]
        assert report["departments"][dept] == totals + triple(*rates)
    assert report["raw"] == triple(Fraction(1198, 2691), Fraction(557, 1835))


def test_weight_schemes():
    data = answer()
    assert data["standard"] == [3873, 4300, 426]
    assert data["equal"] == [3813, 4173, 360]


def test_leave_one_out():
    data, source = answer(), counts()
    for d in "ABCDEF":
        rates = []
        for group in ("Male", "Female"):
            expected_accepts = Fraction(0)
            total = 0
            for dept in set("ABCDEF") - {d}:
                size = sum(n for (code, _, _), n in source.items() if code == dept)
                admits = source[dept, group, "Admitted"]
                expected_accepts += size * Fraction(admits, admits + source[dept, group, "Rejected"])
                total += size
            rates.append(expected_accepts / total)
        assert data["omit"][d] == bp(rates[1] - rates[0])
    assert data["changed"] == [] and data["largest"] == "A"


def test_editorial_limits():
    assert answer()["claims"] == {
        "opposite": "yes", "all_depts": "no", "all_campus": "unknown", "caused": "unknown",
    }

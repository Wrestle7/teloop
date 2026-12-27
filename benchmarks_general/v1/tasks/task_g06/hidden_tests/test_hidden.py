import json
from pathlib import Path


def form():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_review_is_not_admission():
    groups = form()["parties"]
    assert set(groups["new"]) == {"BA", "CH", "CZ", "FR", "MK", "PL"}
    assert set(groups["existing"]) == {"IT", "SK"}
    assert set(groups["not_added"]) == {"ME", "RS"}
    assert set(groups["mixed"]) == {"FR", "SK"}


def test_component_decisions():
    ledger = form()["changes"]
    assert set(ledger) == set("add reshape defer enlarge merge".split()), "五种操作都应登记"
    expected = {
        "add": ("D3", "P01 P06 P08 P09 P10 P12 P15 P17"),
        "reshape": ("D3", "P03 P13 P18"),
        "defer": ("D5", "P02 P05 P07 P14 P19 P20"),
        "enlarge": ("E1", "P11"),
        "merge": ("E2", "P04 P16"),
    }
    for key, (source, records) in expected.items():
        assert ledger[key]["source"] == source
        assert set(ledger[key]["ids"]) == set(records.split())


def test_only_approved_successors():
    assert form()["successors"] == {"P04": "PN", "P11": "DL", "P16": "PN"}


def test_full_property_counts():
    for year, parts, proof in [("2021", 94, {"D4"}), ("2023", 93, {"D4", "E1", "E2", "E3"})]:
        row = form()["totals"][year]
        assert set(row) == {"countries", "parts", "cites"}, f"缺少 {year} 年总量或证据"
        assert (row["countries"], row["parts"]) == (18, parts)
        assert set(row["cites"]) == proof

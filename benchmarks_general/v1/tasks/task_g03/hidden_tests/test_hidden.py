import json
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def test_topic_crosswalk():
    pairs = read()["mapping"]
    original = "PE PJ PI PF PK PA PD PH PL PC".split()
    assert set(original) <= set(pairs), "请补齐第一批获批准的原案对照"
    editions = "RK RB RF RM RD RI RJ RG RL RA".split()
    for key, edition in zip(original, editions):
        assert pairs[key] == {"edition": edition, "history": "H1"}


def test_outliers():
    pairs = read()["mapping"]
    assert {"PB", "PG"} <= set(pairs), "两条未在首批获批的原案也应保留"
    assert pairs["PB"] == {"edition": None, "history": "H3"}
    assert pairs["PG"] == {"edition": "RC", "history": "H2"}


def test_order_by_final_numbers():
    orders = read()["orders"]
    assert set(orders) == set("ABCDE"), "需分别列出五批取卷单"
    for key, sequence in {"A": "", "B": "RD RI RJ", "C": "RK RL RA RE",
                          "D": "RB RM RD RJ RH", "E": "RB RM RD RJ RH RC"}.items():
        assert orders[key]["pull"] == sequence.split()


def test_late_and_missing_are_distinct():
    orders = read()["orders"]
    assert set(orders) == set("ABCDE"), "五批订单均需核查暂缓和缺失"
    for key, expected in zip("ABCDE", ["PA PG PC", "PG RE RH", "PG RH", "PG", ""]):
        assert set(orders[key]["later"]) == set(expected.split())
        assert orders[key]["absent"] == ["PB"]

import csv
import json
import re
from collections import Counter
from pathlib import Path


def unique(fields):
    assert len(dict(fields)) == len(fields)
    return dict(fields)


def table(name):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as handle:
        return {int(row["line"]): row for row in csv.DictReader(handle)}


def entries():
    with Path("allocations.csv").open(encoding="utf-8-sig", newline="") as handle:
        header, *rows = csv.reader(handle, strict=True)
    assert header == ["credit", "sale", "units", "mGBP", "action"]
    assert rows
    for row in rows:
        assert len(row) == 5 and all(re.fullmatch("0|[1-9][0-9]*", n) for n in row[:4])
        yield (*map(int, row[:4]), row[4])


def test_flow_conservation():
    sales, credits = table("sales.csv"), table("returns.csv")
    seen, order, quantities = set(), [], Counter()
    for c, s, qty, amount, action in entries():
        assert c in credits and (c, s) not in seen
        seen.add((c, s))
        note = credits[c]
        assert qty > 0 and amount == qty * int(note["mGBP"])
        quantities[c] += qty
        if s:
            assert action == "match" and s in sales
            assert all(sales[s][f] == note[f] for f in ("client", "sku", "mGBP"))
            assert (sales[s]["timestamp"], s) < (note["timestamp"], c)
        else:
            assert action in {"early", "short", "price"}
        order.append((note["timestamp"], c, s == 0))
    assert order == sorted(order)
    assert quantities == {c: -int(row["qty"]) for c, row in credits.items()}


def test_balances():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"totals", "open", "evidence"}
    assert data["evidence"] in ("source_link", "rule_only")
    totals = {k: [0, 0] for k in ("match", "early", "price", "short")}
    stock = {k: int(v["qty"]) for k, v in table("sales.csv").items()}
    for _, sale, qty, amount, action in entries():
        assert action in totals
        totals[action][0] += qty
        totals[action][1] += amount
        if sale:
            assert sale in stock and stock[sale] >= qty
            stock[sale] -= qty
    assert totals == data["totals"]
    assert data["open"] == [[k, n] for k, n in sorted(stock.items()) if n]
    assert all(type(v) is int for pair in [*data["totals"].values(), *data["open"]] for v in pair)

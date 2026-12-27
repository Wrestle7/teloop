import csv
import json
from pathlib import Path


def unique(pairs):
    assert len(dict(pairs)) == len(pairs)
    return dict(pairs)


def versions():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    assert set(data) == {"2011-06-14", "2011-12-09"}
    with Path("acceptance/items.csv").open(encoding="utf-8", newline="") as f:
        source = list(csv.DictReader(f))
    for cutoff, version in data.items():
        rows = {int(r["line"]): r for r in source if r["timestamp"][:10] <= cutoff}
        assert set(version) == {"current", "keep", "alias", "review", "conflicts", "exposure"}
        assert isinstance(version["current"], dict) and version["current"]
        for key in ("keep", "alias", "exposure"):
            assert isinstance(version[key], list) and all(type(n) is int for n in version[key])
        for key in ("review", "conflicts"):
            assert isinstance(version[key], list)
            for group in version[key]:
                assert isinstance(group, list) and len(group) >= 2
                assert all(type(n) is int and n in rows for n in group)
        yield version, rows


def test_version_coverage():
    for version, rows in versions():
        assert set(version["current"]) == {r["sku"] for r in rows.values()}
        for sku, n in version["current"].items():
            assert type(n) is int and n in rows and rows[n]["sku"] == sku
        refs = version["keep"] + version["alias"]
        assert set(refs) <= rows.keys()
        names = [rows[n]["label"] for n in refs]
        for group in version["review"]:
            assert len({rows[n]["sku"] for n in group}) == len(group)
            assert len({rows[n]["label"] for n in group}) == 1
            names.append(rows[group[0]]["label"])
        assert len(set(names)) == len(names) and set(names) == {r["label"] for r in rows.values()}


def test_conflict_evidence_and_exposure():
    for version, rows in versions():
        seen = set()
        for group in version["conflicts"]:
            assert len({(rows[n]["invoice"], rows[n]["label"]) for n in group}) == 1
            assert len({rows[n]["sku"] for n in group}) > 1
            assert group == sorted(set(group)) and seen.isdisjoint(group)
            seen.update(group)
        flagged = {rows[g[0]]["label"] for g in version["review"]}
        units = [r for r in rows.values() if r["label"] in flagged]
        assert version["exposure"] == [
            sum(int(r["qty"]) for r in units),
            sum(int(r["qty"]) * int(r["mGBP"]) for r in units),
        ]

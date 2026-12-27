import csv
import json
from datetime import datetime, timedelta
from pathlib import Path


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8-sig"))


def records(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def test_event_window_and_citations():
    rows = records("events.csv")
    assert len(rows) == 13, "按实际发生时刻和原始震级核对入册数"
    catalogs = {name: {row["id"]: row for row in records(path)}
                for name, path in [("G", "acceptance/event-global.csv"), ("R", "acceptance/event-region.csv")]}
    for row in rows:
        sources = [tag for tag, data in catalogs.items() if row["id"] in data]
        assert row["source"] == "".join(sources)
        original = catalogs[sources[0]][row["id"]]
        local = datetime.fromisoformat(original["time"]) - timedelta(hours=7)
        assert row["local"] == local.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        assert row["shift"] == ("A" if row["local"] < "2019-07-05 20:22:35.630" else "B")


def test_exclusions_and_rounding():
    data = read()
    assert data["excluded"]["outside"] == ["us70004b08"]
    assert data["excluded"]["time"] == []
    assert set(data["excluded"]["low"]) == {"ci37222204", "ci37219492", "ci38457591", "ci38457615"}
    assert set(data["rounding_only"]) == {"ci37219492", "ci38457591"}


def test_counts_and_peaks():
    data = read()
    assert data["counts"] == {"unique": 18, "overlap": 11, "raw_qualified": 24}
    assert data["shifts"] == {
        "A": {"count": 5, "peak": "ci38457511", "types": {"mw": 2, "mlr": 3}},
        "B": {"count": 8, "peak": "ci37219164", "types": {"mlr": 8}},
    }


def test_coverage_limit():
    assert read()["coverage"] == {
        "whole45": "covered", "whole43": "gap", "late43": "covered", "late40": "gap",
    }

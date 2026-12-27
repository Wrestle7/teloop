import csv
import json
from datetime import datetime, timedelta
from pathlib import Path


def rows(name):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


def stamp(row):
    return datetime.fromisoformat(row["date"] + " " + row["td"])


def events():
    table = {(r["date"], r["saros"]): r for r in rows("decade.csv")}
    for entry in rows("century.csv"):
        match = table[entry["date"], entry["saros"]]
        yield entry, match


def duration(row):
    m, s = map(int, row["central_mmss"].split(":"))
    return timedelta(minutes=m, seconds=s)


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8"))


def test_both_versions_including_omissions():
    assert read()["drift"] == {
        e["id"]: (stamp(e) - stamp(m)) // timedelta(seconds=1)
        for e, m in events() if stamp(e) != stamp(m)
    }


def test_selection_and_local_day():
    data = read()
    assert isinstance(data["program"], dict)
    excluded = {}
    for e, m in events():
        if m["kind"] == "P":
            excluded[e["id"]] = "PARTIAL"
        elif m["kind"] == "A" and duration(m) < timedelta(minutes=5):
            excluded[e["id"]] = "SHORT"
        else:
            peak = stamp(e) - timedelta(seconds=int(e["delta_seconds"])) + timedelta(hours=8)
            assert e["id"] in data["program"]
            assert data["program"][e["id"]]["peak"] == peak.isoformat(" ")
    assert data["excluded"] == excluded


def test_first_slot_and_recaps():
    data = read()
    assert isinstance(data["program"], dict) and data["program"]
    recap = []
    for e, m in events():
        if e["id"] not in data["program"]:
            continue
        row = data["program"][e["id"]]
        assert m["central_mmss"]
        peak = datetime.fromisoformat(row["peak"])
        ready = peak + duration(m) + timedelta(minutes=15)
        midnight = ready.replace(hour=0, minute=0, second=0)
        tick = timedelta(minutes=15)
        t = midnight + ((ready - midnight) // tick) * tick
        if t < ready:
            t += tick
        while True:
            bounds = (630, 2200) if t.weekday() < 5 else (900, 1200)
            if bounds[0] <= 100 * t.hour + t.minute <= bounds[1]:
                break
            t += tick
        assert row["slot"] == t.isoformat(" ")
        if t - peak > timedelta(hours=6):
            recap.append((t, e["id"]))
    assert data["recap"] == [k for _, k in sorted(recap)]

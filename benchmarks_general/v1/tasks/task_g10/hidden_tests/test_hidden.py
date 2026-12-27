import csv
import json
from datetime import date, datetime, timedelta
from functools import cache
from pathlib import Path


def rows(name):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


@cache
def sailings():
    calendar = rows("calendar.csv")
    legs = rows("legs.csv")
    result = {}
    for n in range(2, 19):
        day = date(2027, 8, n)
        schedules = {r["calendar"] for r in calendar
                     if r["first"] <= day.isoformat() <= r["last"]
                     and str(day.isoweekday()) in r["iso_weekdays"].split()}
        for leg in legs:
            if leg["calendar"] in schedules:
                result[f"{n:02}-{leg['leg']}"] = (
                    leg["from"] + leg["to"],
                    datetime.fromisoformat(f"{day} {leg['depart_cdt']}"),
                    datetime.fromisoformat(f"{day} {leg['arrive_cdt']}"),
                )
    return result


def frontier(day):
    trips = sailings()
    paths = [(k,) for k, (pair, dep, _) in trips.items() if pair == "GW" and dep.day == day]
    if not paths:
        return "NO_START"
    for pair, lo, hi, blocked in [("WR", 1080, 4320, "NO_NORTH"),
                                  ("RW", 2160, 5760, "NO_SOUTH"),
                                  ("WG", 75, 1800, "NO_HOME")]:
        paths = [p + (k,) for p in paths for k, (edge, depart, _) in trips.items()
                 if edge == pair and timedelta(minutes=lo)
                 <= depart - trips[p[-1]][2] <= timedelta(minutes=hi)]
        if not paths:
            return blocked
    return paths


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8"))


def test_reachable_or_furthest_block():
    data = read()
    for n in range(2, 15):
        row, feasible = data[f"{n:02}"], frontier(n)
        if isinstance(feasible, str):
            assert row == feasible
        else:
            assert isinstance(row, dict) and tuple(row["legs"]) in feasible


def test_local_stop_durations():
    for plan in read().values():
        if isinstance(plan, dict):
            trip = [sailings()[k] for k in plan["legs"]]
            assert plan["wait_min"] == [(b[1] - a[2]) // timedelta(minutes=1)
                                        for a, b in zip(trip, trip[1:])]


def test_earliest_arrival_then_latest_start():
    trips = sailings()

    def rank(path):
        return (trips[path[3]][2], datetime.max - trips[path[0]][1],
                trips[path[1]][1], trips[path[2]][1])

    for day, plan in read().items():
        if isinstance(plan, dict):
            assert rank(plan["legs"]) == min(map(rank, frontier(int(day))))

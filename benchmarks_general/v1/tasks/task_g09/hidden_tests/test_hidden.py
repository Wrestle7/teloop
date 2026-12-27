import csv
import json
from collections import Counter
from itertools import groupby, pairwise, product
from pathlib import Path


def minutes(value):
    h, m = map(int, value.split(":"))
    return h * 60 + m


def rows(name):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


TALKS = {r["id"]: (minutes(r["start"]), minutes(r["end"]), r["room"])
         for r in rows("programme.csv")}
BRIEF = {r["id"]: (r["desk"], int(r["points"])) for r in rows("brief.csv")}


def available(ids, lunch):
    events = [TALKS[k] for k in ids]
    if any(s < lunch + 45 and lunch < e for s, e, _ in events):
        return False
    for (_, end, origin), (start, _, target) in pairwise(events):
        if end > start:
            return False
        if origin != target:
            gap = max(lunch - end, start - lunch - 45) if end <= lunch < start else start - end
            if gap < 15:
                return False
    return True


def candidates(scenario, lunch):
    ordered = sorted(TALKS, key=TALKS.get)
    hours = [[None] + list(group) for _, group in groupby(ordered, lambda k: TALKS[k][0])]
    for arrangement in product(*hours):
        ids = [k for k in arrangement if k]
        if len(ids) < 6 or (scenario == "restricted" and "J18" in ids):
            continue
        if not available(ids, lunch):
            continue
        if min(Counter(TALKS[k][2] for k in ids).values()) < 2 or len({TALKS[k][2] for k in ids}) < 2:
            continue
        if Counter(BRIEF[k][0] for k in ids) >= Counter(P=1, R=2, A=1, D=2):
            yield sum(BRIEF[k][1] for k in ids)


def test_time_and_transfer():
    data = json.loads(Path("answer.json").read_text(encoding="utf-8"))
    for slots in data.values():
        for start, plan in slots.items():
            if plan is not None:
                assert available(plan["sessions"], minutes(start))


def check_maxima(scenario):
    by_time = json.loads(Path("answer.json").read_text(encoding="utf-8"))[scenario]
    for start in ("12:05", "13:05", "14:05"):
        bound = max(candidates(scenario, minutes(start)), default=None)
        plan = by_time[start]
        if bound is None:
            assert plan is None
        else:
            assert plan is not None and bound == plan["points"]
            assert sum(BRIEF[k][1] for k in plan["sessions"]) == bound


def test_normal_optima():
    check_maxima("normal")


def test_restricted_and_impossible():
    check_maxima("restricted")

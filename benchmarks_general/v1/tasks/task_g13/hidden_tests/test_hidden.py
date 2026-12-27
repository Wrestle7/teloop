import csv
import json
from collections import Counter
from fractions import Fraction
from functools import cache
from itertools import combinations
from pathlib import Path


def rows(file):
    with Path(file).open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source))


DEPOTS = {r["state"]: r for r in rows("acceptance/depots.csv")}
POP = {r["state"]: int(r["residents_2020"]) for r in rows("acceptance/population.csv")}


def ledger():
    frozen, history = {}, []
    while True:
        active = POP.keys() - frozen.keys()
        total = sum(POP[s] for s in active)
        left = 80 - sum(frozen.values()) - 2 * len(active)
        exact = {s: 2 + Fraction(POP[s] * left, total) for s in active}
        draft = {s: int(v) for s, v in exact.items()}
        order = sorted(active, key=lambda s: (draft[s] - exact[s], s))
        for s in order[:80 - sum(frozen.values()) - sum(draft.values())]:
            draft[s] += 1
        if not history:
            initial = draft.copy()
        over = sorted(s for s in active if draft[s] > int(DEPOTS[s]["limit"]))
        if not over:
            return initial, history, frozen | draft
        history.append(over)
        frozen.update({s: int(DEPOTS[s]["limit"]) for s in over})


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8"))


def test_capped_rounds():
    data = read()
    assert (data["first"], data["freeze"], data["final"]) == ledger()


def test_truck_access_and_capacity():
    loads, stops, visits = Counter(), Counter(), Counter()
    for row in rows("dispatch.csv"):
        run, state = row["run"], row["state"]
        assert run in DEPOTS[state]["allowed_runs"].split()
        loads[run] += int(row["boxes"])
        stops[run] += 1
        visits[state] += 1
    assert loads == Counter(dict.fromkeys("ABCD", 20))
    assert max(stops.values()) <= 3 and max(visits.values()) <= 2


def test_shortest_manifest():
    final = ledger()[2]
    states = sorted(final, key=final.get, reverse=True)

    def choices(state):
        runs = ["ABCD".index(k) for k in DEPOTS[state]["allowed_runs"].split()]
        total = final[state]
        for i in runs:
            yield [(i, total)]
        for i, j in combinations(runs, 2):
            for n in range(2, total - 1):
                yield [(i, n), (j, total - n)]

    @cache
    def minimum(index, free, stops):
        if index == len(states):
            return sum(stops) if not any(free) else float("inf")
        best = float("inf")
        for candidate in choices(states[index]):
            if all(free[i] >= n and stops[i] < 3 for i, n in candidate):
                capacity, count = list(free), list(stops)
                for i, n in candidate:
                    capacity[i] -= n
                    count[i] += 1
                best = min(best, minimum(index + 1, tuple(capacity), tuple(count)))
        return best

    assert len(rows("dispatch.csv")) == read()["stops"] == minimum(0, (20,) * 4, (0,) * 4)

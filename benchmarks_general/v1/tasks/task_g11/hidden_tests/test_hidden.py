import csv
import json
from decimal import Decimal
from itertools import combinations
from pathlib import Path


def rows(name, key):
    with Path("acceptance", name).open(encoding="utf-8", newline="") as source:
        return {r[key]: r for r in csv.DictReader(source)}


ART = rows("catalog.csv", "id")
WALLS = rows("walls.csv", "wall")


def size(k, axis):
    return int(Decimal(ART[k][axis + "_cm"]) * 10)


def room(wall, works):
    return int(WALLS[wall]["width_mm"]) - 2 * 65 - sum(size(k, "width") + 40 for k in works)


def accepts(wall, works):
    a, b, c = sorted(size(k, "height") for k in works)
    return a < 500 <= b <= 900 < c and c + 40 <= int(WALLS[wall]["height_mm"])


def layouts(remaining, walls):
    if not walls:
        yield ()
        return
    for group in combinations(remaining, 3):
        if accepts(walls[0], group):
            for tail in layouts(remaining.difference(group), walls[1:]):
                yield (room(walls[0], group), *tail)


def read():
    return json.loads(Path("answer.json").read_text(encoding="utf-8"))


def test_frames_and_order():
    for plan in read().values():
        assert plan["walls"].keys() == WALLS.keys()
        for wall, ids in plan["walls"].items():
            assert isinstance(ids, list) and len(ids) == 3 and set(ids) <= ART.keys()
            assert accepts(wall, ids)
            assert ids == sorted(ids, key=lambda k: (int(ART[k]["year_first"]), k))


def test_existing_clearance():
    plan = read()["existing"]
    gap = plan["gap_mm"]
    assert type(gap) is int and gap >= 0
    assert all(room(w, ids) >= 2 * gap for w, ids in plan["walls"].items())
    assert gap == max(min(sizes) // 2 for sizes in layouts(set(ART), list(WALLS)))


def test_added_materials():
    plan = read()["upgrade"]
    assert type(plan["total_mm"]) is int and plan["total_mm"] >= 0
    assert plan["add_mm"] == {w: max(0, 320 - room(w, ids)) for w, ids in plan["walls"].items()}
    assert plan["total_mm"] == min(sum(max(0, 320 - s) for s in sizes)
                                   for sizes in layouts(set(ART), list(WALLS)))

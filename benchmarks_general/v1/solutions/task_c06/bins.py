"""Count or average samples on a visible hexagonal grid."""

from fractions import Fraction

from hexgrid import locate


def aggregate(points, radius, *, values=None, mincnt=None, scale=1):
    if type(radius) is not int or not 0 <= radius <= 120:
        raise ValueError("radius")
    if type(scale) is not int or scale <= 0:
        raise ValueError("scale")
    measured = values is not None
    if mincnt is None:
        mincnt = 1 if measured else 0
    if type(mincnt) is not int or mincnt < 0:
        raise ValueError("mincnt")

    totals = {}
    data = zip(points, values, strict=True) if measured else ((p, 1) for p in points)
    for point, value in data:
        q, r = locate(point, scale=scale)
        if value is None:
            continue
        if type(value) is not int:
            raise ValueError("observation")
        if max(abs(q), abs(r), abs(q + r)) <= radius:
            count, total = totals.get((q, r), (0, 0))
            totals[q, r] = count + 1, total + value

    if mincnt == 0:
        for q in range(-radius, radius + 1):
            for r in range(max(-radius, -radius - q), min(radius, radius - q) + 1):
                totals.setdefault((q, r), (0, 0))
    rows = []
    for (q, r), (count, total) in sorted(totals.items()):
        if count >= mincnt:
            value = count
            if measured:
                value = Fraction(total, count) if count else None
            rows.append((q, r, count, value))
    return tuple(rows)

"""Count or average samples on a visible hexagonal grid."""

from hexgrid import locate


def aggregate(points, radius, *, values=None, mincnt=None, scale=1):
    threshold = mincnt or 0
    totals = {}
    data = zip(points, values) if values is not None else ((p, 1) for p in points)
    for point, observation in data:
        q, r = locate(point, scale=scale)
        if max(abs(q), abs(r), abs(q + r)) > radius:
            continue
        totals.setdefault((q, r), []).append(observation or 0)
    rows = []
    for (q, r), group in sorted(totals.items()):
        count = len(group)
        if values is None and count >= threshold:
            rows.append((q, r, count, count))
        elif values is not None and count > threshold:
            rows.append((q, r, count, sum(group) / count))
    return tuple(rows)

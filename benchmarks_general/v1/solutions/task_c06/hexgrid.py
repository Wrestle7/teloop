"""Assign a point to a hexagonal grid."""


def locate(point, *, scale=1):
    if type(scale) is not int or scale <= 0:
        raise ValueError("scale")
    if not isinstance(point, tuple) or len(point) != 2 or any(type(v) is not int for v in point):
        raise ValueError("point")
    x, y = point
    q0, r0 = x // scale, y // scale

    def distance(cell):
        q, r = cell
        a, b = x - q * scale, y - r * scale
        return a * a + a * b + b * b

    candidates = ((q, r) for q in (q0, q0 + 1) for r in (r0, r0 + 1))
    return min(candidates, key=distance)

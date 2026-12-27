"""Assign a point to a hexagonal grid."""


def locate(point, *, scale=1):
    x, y = point
    return round(x / scale), round(y / scale)

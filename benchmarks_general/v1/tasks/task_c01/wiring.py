"""Compile a transform's upstream wiring."""


def paths(model):
    if not isinstance(model, tuple) or len(model) != 3:
        raise ValueError("model")
    op, left, right = model
    if op == "stage":
        if not isinstance(left, int) or left <= 0 or not isinstance(right, tuple) or not right:
            raise ValueError("stage")
        rows = []
        for sources in right:
            if not isinstance(sources, tuple):
                raise ValueError("sources")
            row = [0] * left
            for source in sources:
                if not isinstance(source, int) or source >= left:
                    raise ValueError("source")
                row[source] += 1
            rows.append(tuple(row))
        return tuple(rows)

    a, b = paths(left), paths(right)
    if op == "join":
        upper = tuple(row + (0,) * len(b[0]) for row in a)
        if right[0] != "stage":
            b = tuple((1,) * len(row) for row in b)
        return upper + tuple((0,) * len(a[0]) + row for row in b)
    if op == "then":
        return tuple(
            tuple(int(any(x and y for x, y in zip(row, col))) for col in zip(*a))
            for row in b
        )
    if op == "overlay":
        return tuple(tuple(x + y for x, y in zip(u, v)) for u, v in zip(a, b))
    raise ValueError("operation")

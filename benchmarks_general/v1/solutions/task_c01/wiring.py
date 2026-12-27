"""Compile a transform's upstream wiring."""


def paths(model):
    if not isinstance(model, tuple) or len(model) != 3:
        raise ValueError("model")
    op, left, right = model
    if op == "stage":
        if type(left) is not int or left <= 0 or not isinstance(right, tuple) or not right:
            raise ValueError("stage")
        rows = []
        for sources in right:
            if not isinstance(sources, tuple):
                raise ValueError("sources")
            row = [0] * left
            for source in sources:
                if type(source) is not int or not 0 <= source < left:
                    raise ValueError("source")
                row[source] += 1
            rows.append(tuple(row))
        return tuple(rows)

    a, b = paths(left), paths(right)
    if op == "join":
        upper = tuple(row + (0,) * len(b[0]) for row in a)
        return upper + tuple((0,) * len(a[0]) + row for row in b)
    if op == "then":
        if len(a) != len(b[0]):
            raise ValueError("serial dimensions")
        columns = tuple(zip(*a))
        return tuple(
            tuple(sum(x * y for x, y in zip(row, col)) for col in columns)
            for row in b
        )
    if op == "overlay":
        if len(a) != len(b) or len(a[0]) != len(b[0]):
            raise ValueError("overlay dimensions")
        return tuple(tuple(x + y for x, y in zip(u, v)) for u, v in zip(a, b))
    raise ValueError("operation")

"""Export a journal for the test report."""


def freeze(journal):
    return tuple((name, record.levelno, str(record.msg)) for name, record in journal.history())


def stats(journal):
    groups = {}
    for name, level, text in freeze(journal):
        groups.setdefault(name, []).append((level, text))
    result = []
    for name in sorted(groups):
        rows = groups[name]
        level, text = max(rows)
        result.append((name, len(rows), len(set(rows)), level, text))
    return tuple(result)

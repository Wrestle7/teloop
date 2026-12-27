"""Export a journal for the test report."""


def freeze(journal):
    return tuple((name, record.levelno, record.getMessage()) for name, record in journal.history())


def stats(journal):
    groups = {}
    for name, level, text in freeze(journal):
        groups.setdefault(name, []).append((level, text))
    result = []
    for name, rows in groups.items():
        level, text = max(rows, key=lambda row: row[0])
        distinct = len({message for _, message in rows})
        result.append((name, len(rows), distinct, level, text))
    return tuple(result)

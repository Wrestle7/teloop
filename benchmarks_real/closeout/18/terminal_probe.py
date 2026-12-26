"""Linux 真实伪终端上的计数和最终显示。Click 的进度刷新用 CR，结束时才输出换行。"""
from contextlib import contextmanager
import os
from select import select
from time import monotonic

import click


@contextmanager
def terminal():
    reader, writer = os.openpty()
    try:
        with os.fdopen(writer, "w") as output:
            yield output, reader
    finally:
        os.close(reader)


def finished_output(output, reader):
    output.flush()
    deadline = monotonic() + 2
    data = bytearray()
    while not data.endswith(b"\n"):
        remaining = deadline - monotonic()
        if remaining <= 0 or not select([reader], [], [], remaining)[0]:
            raise TimeoutError(f"未收到进度条的结束换行 {data!r}")
        chunk = os.read(reader, 8192)
        if not chunk:
            break
        data.extend(chunk)
    return data


def test_iteration():
    with terminal() as (out, reader):
        with click.progressbar(range(7), file=out, show_pos=True, update_min_steps=3) as bar:
            assert list(bar) == list(range(7))
        assert bar.pos == 7 and bar.finished
        assert b"7/7" in finished_output(out, reader)


def test_manual():
    for length, threshold in [(9, 4), (20, 7), (20, 25)]:
        with terminal() as (out, reader):
            with click.progressbar(length=length, file=out, show_pos=True, update_min_steps=threshold) as bar:
                for _ in range(length):
                    bar.update(1)
            assert bar.pos == length and bar.finished
            rendered = finished_output(out, reader)
            assert f" 1/{length}".encode() not in rendered
            assert f"{length}/{length}".encode() in rendered


def test_partial():
    with terminal() as (out, reader):
        with click.progressbar(length=17, file=out, show_pos=True, update_min_steps=4) as bar:
            bar.update(4)
            bar.update(2)
        assert bar.pos == 6 and not bar.finished
        assert b"6/17" in finished_output(out, reader)

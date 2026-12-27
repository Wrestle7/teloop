"""A logging handler with an active capture phase."""

import logging
from contextlib import contextmanager


class Journal(logging.Handler):
    def __init__(self):
        super().__init__()
        self._stages = {}
        self._stack = []
        self._events = []

    @contextmanager
    def phase(self, name, minimum=None):
        self._stack.append((name, minimum or 0, self.get_records(name)))
        try:
            yield
        finally:
            self._stack.pop()

    def get_records(self, name):
        return self._stages.setdefault(name, [])

    @property
    def records(self):
        return self._stack[-1][2]

    def emit(self, record):
        if self._stack:
            name, threshold, current = self._stack[-1]
            if record.levelno >= threshold:
                current.append(record)
                self._events.append((name, record))

    def clear(self):
        name, minimum, _ = self._stack[-1]
        self._stack[-1] = (name, minimum, [])

    def history(self):
        return tuple(self._events)

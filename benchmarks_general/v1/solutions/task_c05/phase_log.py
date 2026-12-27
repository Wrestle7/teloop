"""A logging handler with an active capture phase."""

import logging
from contextlib import contextmanager
from contextvars import ContextVar


class Journal(logging.Handler):
    def __init__(self):
        super().__init__()
        self._stages = {}
        self._active = ContextVar("journal_phases", default=())
        self._events = []

    @contextmanager
    def phase(self, name, minimum=None):
        stack = self._active.get()
        if not isinstance(name, str) or not name or any(key == name for key, _ in stack):
            raise ValueError("invalid or nested phase")
        if minimum is None:
            minimum = stack[-1][1] if stack else 0
        elif type(minimum) is not int or minimum < 0:
            raise ValueError("invalid level")
        token = self._active.set(stack + ((name, minimum),))
        try:
            yield
        finally:
            self._active.reset(token)

    def get_records(self, name):
        return self._stages.setdefault(name, [])

    def _current(self):
        stack = self._active.get()
        if not stack:
            raise RuntimeError("no active phase")
        return stack[-1][0]

    @property
    def records(self):
        return self.get_records(self._current())

    def emit(self, record):
        stack = self._active.get()
        if stack:
            name, threshold = stack[-1]
            if record.levelno >= threshold:
                self.get_records(name).append(record)
                self._events.append((name, record))

    def clear(self):
        name = self._current()
        self.get_records(name).clear()
        self._events = [pair for pair in self._events if pair[0] != name]

    def history(self):
        return tuple(self._events)

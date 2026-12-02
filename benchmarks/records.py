"""Bounded benchmark capture with explicit accounting for overwritten records."""

from collections import deque
from threading import Lock


class Records:
    def __init__(self, capacity):
        self._lock = Lock()
        self._items = deque(maxlen=capacity)
        self._recorded = 0

    def add(self, item):
        with self._lock:
            self._items.append(item)
            self._recorded += 1

    def export(self):
        with self._lock:
            return {"recorded": self._recorded, "overwritten": self._recorded - len(self._items),
                    "records": list(self._items)}

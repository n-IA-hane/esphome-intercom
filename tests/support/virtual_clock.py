"""A deterministic monotonic callback scheduler, with no Call decisions."""

from dataclasses import dataclass, field
import heapq
import itertools


@dataclass(order=True)
class Scheduled:
    when: float
    order: int
    callback: object = field(compare=False)
    cancelled: bool = field(default=False, compare=False)

    def cancel(self):
        self.cancelled = True


class VirtualClock:
    def __init__(self):
        self.now = 0.0
        self._order = itertools.count()
        self._scheduled = []

    def time(self):
        return self.now

    def call_later(self, delay, callback):
        handle = Scheduled(self.now + max(0.0, delay), next(self._order), callback)
        heapq.heappush(self._scheduled, handle)
        return handle

    @property
    def pending(self):
        return tuple(handle for handle in self._scheduled if not handle.cancelled)

    def advance(self, seconds):
        if seconds < 0:
            raise ValueError("A monotonic clock cannot go backwards")
        target = self.now + seconds
        while self._scheduled and self._scheduled[0].when <= target:
            handle = heapq.heappop(self._scheduled)
            self.now = handle.when
            if not handle.cancelled:
                handle.callback()
        self.now = target

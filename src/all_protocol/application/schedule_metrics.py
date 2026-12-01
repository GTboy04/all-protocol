"""Opt-in, bounded scheduler measurements owned by the session's I/O loop."""

from collections import Counter, deque
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class WorkTiming:
    operation_id: int
    group: str
    ready_at: float
    selected_at: float
    completed_at: float
    successful: bool
    points: int


@dataclass(frozen=True, slots=True)
class ProtocolTiming:
    operation_id: int | None
    request_id: int
    operation: str
    started_at: float
    completed_at: float
    error: str | None
    cancelled: bool


@dataclass(frozen=True, slots=True)
class CycleTiming:
    operation_id: int
    group: str
    due_at: float
    started_at: float
    completed_at: float
    previous_completed_at: float | None
    skipped: int
    successful: bool


type Timing = WorkTiming | ProtocolTiming | CycleTiming


class ScheduleMetrics:
    """Recent raw records, never a persistence queue or an unbounded trace.

    Read on the owning loop. Consumers must copy records before crossing threads.
    Overwrites are counted so summaries cannot silently imply complete history.
    """

    def __init__(self, capacity=10000):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("指标容量必须为正整数")
        self._records = deque(maxlen=capacity)
        self.recorded = Counter()
        self.overwritten = Counter()

    def record(self, timing: Timing):
        if len(self._records) == self._records.maxlen:
            self.overwritten[type(self._records[0]).__name__] += 1
        self._records.append(timing)
        self.recorded[type(timing).__name__] += 1

    def snapshot(self) -> tuple[Timing, ...]:
        return tuple(self._records)

    def reset(self):
        self._records.clear()
        self.recorded.clear()
        self.overwritten.clear()

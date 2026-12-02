"""Rolling trend history for selected points, independent of Qt.

``SampleStore`` keeps only the newest sample per point because a table needs
exactly one value to show.  A trend needs the last N of them.  This module is
that history, and it deliberately does not read from the store: the store
carries the last good value forward across a failed read so a table never
goes blank, and a trend that copied that would draw a flat, healthy-looking
line through a timeout.  A trend stores what the device answered, including
``None`` for a failed answer, and lets quality decide how it is drawn.

Only subscribed points are buffered, so memory is bounded by what the user put
on a chart (``MAX_SERIES`` x ``CAPACITY`` samples), never by the size of the
point tables.

The quality rules mirror :meth:`SampleStore.update
<all_protocol.application.sampling.SampleStore.update>`; the two must agree on
what a bad answer looks like.
"""

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import math

from .contracts import DeviceEvent, ErrorKind, TableReadUpdate
from .sampling import Quality

#: Samples kept per subscribed point.  At a 1 s poll that is 10 minutes of
#: history; faster polling trades age for resolution, not memory.
CAPACITY = 600
#: Concurrent series.  A chart with more lines than this is unreadable anyway.
MAX_SERIES = 8

#: Point identity: (device_id, table_id, point_id).
Key = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class TrendSample:
    """One plotted sample: what the device answered, when, and how reliable."""

    at: datetime
    value: float | None
    quality: Quality


def _quality(update) -> tuple[Quality, bool]:
    """Map one read update to (quality, valid); mirrors ``SampleStore.update``."""
    point = update.points[0] if update.points and len(update.points) == 1 else None
    value = point.value if point is not None else None
    quality = {ErrorKind.TIMEOUT: Quality.TIMEOUT,
               ErrorKind.DISCONNECTED: Quality.DISCONNECTED}.get(update.entry.error, Quality.PROTOCOL)
    valid = update.entry.error is None and value is not None and not (
        isinstance(value, float) and not math.isfinite(value))
    if point is not None and point.metadata is not None:
        quality = Quality.UNCERTAIN if point.metadata.quality == "Uncertain" else Quality.BAD
    return quality, valid


class TrendBuffer:
    """Rolling per-point history, fed from the same device events the UI sees."""

    def __init__(self, capacity: int = CAPACITY, max_series: int = MAX_SERIES) -> None:
        self.capacity = capacity
        self.max_series = max_series
        self._series: dict[Key, deque[TrendSample]] = {}

    # -- subscription ------------------------------------------------------

    def subscribe(self, key: Key) -> bool:
        """Start buffering one point.  Returns False when the chart is full."""
        if key in self._series:
            return True
        if len(self._series) >= self.max_series:
            return False
        self._series[key] = deque(maxlen=self.capacity)
        return True

    def unsubscribe(self, key: Key) -> None:
        """Stop buffering one point and forget its history."""
        self._series.pop(key, None)

    def subscribed(self) -> tuple[Key, ...]:
        return tuple(self._series)

    def clear(self) -> None:
        """Forget every series, e.g. when the workspace is closed."""
        self._series.clear()

    def forget_device(self, device_id: str) -> None:
        """Drop every series of one removed device."""
        for key in [key for key in self._series if key[0] == device_id]:
            del self._series[key]

    # -- ingestion ---------------------------------------------------------

    def observe(self, event: DeviceEvent) -> None:
        """Record one device event; a non-table read is ignored."""
        payload = event.payload
        if not isinstance(payload, TableReadUpdate):
            return
        series = self._series.get((event.device_id, payload.table_id, payload.point_id))
        if series is None:
            return
        quality, valid = _quality(payload.update)
        point = payload.update.points[0] if payload.update.points and len(payload.update.points) == 1 else None
        value = point.value if point is not None else None
        series.append(TrendSample(
            payload.update.entry.time,
            value if valid and isinstance(value, (int, float)) else None,
            Quality.GOOD if valid else quality,
        ))

    # -- queries ----------------------------------------------------------

    def series(self, key: Key) -> tuple[TrendSample, ...]:
        """The full rolling history of one point, oldest first."""
        return tuple(self._series.get(key, ()))

    def segments(self, key: Key) -> tuple[tuple[TrendSample, ...], ...]:
        """Split one series into runs of consecutive good samples.

        A failed read breaks the line instead of being bridged, so a timeout
        reads as a hole in the trend, not as a flat line.  The bad samples
        themselves stay in :meth:`series` for the renderer to mark.
        """
        runs: list[tuple[TrendSample, ...]] = []
        current: list[TrendSample] = []
        for sample in self.series(key):
            if sample.quality is Quality.GOOD and sample.value is not None:
                current.append(sample)
            else:
                if current:
                    runs.append(tuple(current))
                current = []
        if current:
            runs.append(tuple(current))
        return tuple(runs)

    def span(self) -> tuple[datetime, datetime] | None:
        """Oldest and newest timestamp over all series; None when empty."""
        first = last = None
        for series in self._series.values():
            if series:
                start, end = series[0].at, series[-1].at
                first = start if first is None else min(first, start)
                last = end if last is None else max(last, end)
        return (first, last) if first is not None else None


def downsample(samples: tuple[TrendSample, ...], max_points: int) -> tuple[TrendSample, ...]:
    """Reduce a good-run to at most ``max_points`` extremes, in time order.

    Each bucket of the run contributes its minimum and its maximum, so a
    one-cycle spike between two ordinary samples survives compression instead
    of being averaged away - which is exactly the evidence a trend exists to
    keep.  Inputs must be one good segment; feed each :meth:`TrendBuffer.segments`
    run separately.
    """
    if max_points < 2 or len(samples) <= max_points:
        return samples
    buckets = max_points // 2
    size = len(samples)
    picked: list[TrendSample] = []
    for index in range(buckets):
        start = index * size // buckets
        end = (index + 1) * size // buckets
        bucket = samples[start:max(end, start + 1)]
        if not bucket:
            continue
        low = min(bucket, key=lambda item: item.value)
        high = max(bucket, key=lambda item: item.value)
        pair = (low, high) if low.at <= high.at else (high, low)
        for candidate in pair:
            if not picked or picked[-1] != candidate:
                picked.append(candidate)
    return tuple(picked)

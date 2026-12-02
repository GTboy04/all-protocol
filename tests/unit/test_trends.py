"""TrendBuffer: rolling history for charted points, quality-first."""

from datetime import datetime, timedelta, timezone

from all_protocol.adapters.modbus_tcp.model import Area, ModbusTarget
from all_protocol.application.contracts import (
    Command,
    DeviceEvent,
    ErrorKind,
    JournalEntry,
    Point,
    ReadUpdate,
    SessionState,
    TableReadUpdate,
)
from all_protocol.application.sampling import Quality
from all_protocol.application.trends import TrendBuffer, downsample

AT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
TARGET = ModbusTarget(1, Area.HR, 0, 1)


def read_update(value, *, at, error=None):
    entry = JournalEntry(
        7, at, "读取", "HR / 0", "0x03", 3, "成功" if error is None else "失败",
        error=error, detail="" if error is None else "响应超时", device_id="dev",
    )
    points = (Point("HR 0", "0", value),) if value is not None else None
    return ReadUpdate(Command(TARGET), entry, points, generation=4)


def at(index: int) -> datetime:
    return AT + timedelta(seconds=index)


def table_event(value, index, *, error=None):
    payload = TableReadUpdate("t1", "p1", read_update(value, at=at(index), error=error))
    return DeviceEvent("dev", "s1", 4, "run-1", payload)


def feed(buffer, count, values=None):
    buffer.subscribe(("dev", "t1", "p1"))
    for index in range(count):
        value = values[index] if values else index
        error = ErrorKind.TIMEOUT if value is None else None
        buffer.observe(table_event(value, index, error=error))
    return buffer


def test_only_subscribed_points_are_buffered():
    buffer = TrendBuffer()
    buffer.observe(table_event(1, 0))
    assert buffer.series(("dev", "t1", "p1")) == ()
    assert buffer.subscribed() == ()


def test_a_rolling_series_forgets_its_oldest_samples():
    buffer = TrendBuffer(capacity=5)
    feed(buffer, 12)
    series = buffer.series(("dev", "t1", "p1"))
    assert [sample.value for sample in series] == [7, 8, 9, 10, 11]
    assert buffer.span() == (at(7), at(11))


def test_subscription_cap_keeps_memory_bounded():
    buffer = TrendBuffer(max_series=2)
    assert buffer.subscribe(("dev", "t1", "p1"))
    assert buffer.subscribe(("dev", "t1", "p2"))
    assert not buffer.subscribe(("dev", "t2", "p1")), "the chart must refuse more series"
    buffer.unsubscribe(("dev", "t1", "p1"))
    assert buffer.subscribe(("dev", "t2", "p1")), "unsubscribing frees a slot"
    buffer.clear()
    assert buffer.subscribed() == ()


def test_a_failed_read_is_a_hole_not_the_last_good_value():
    buffer = TrendBuffer()
    feed(buffer, 3, values=[20, None, 22])
    series = buffer.series(("dev", "t1", "p1"))
    assert [(sample.value, sample.quality) for sample in series] == [
        (20, Quality.GOOD), (None, Quality.TIMEOUT), (22, Quality.GOOD),
    ]
    assert series[1].at == at(1), "the failed attempt still happened at its own time"


def test_segments_break_the_line_where_quality_drops():
    buffer = TrendBuffer()
    feed(buffer, 6, values=[1, None, 3, None, None, 6])
    segments = buffer.segments(("dev", "t1", "p1"))
    assert [[sample.value for sample in segment] for segment in segments] == [[1], [3], [6]]


def test_all_good_samples_form_one_segment():
    buffer = TrendBuffer()
    feed(buffer, 5)
    segments = buffer.segments(("dev", "t1", "p1"))
    assert len(segments) == 1 and len(segments[0]) == 5


def test_downsample_keeps_the_extreme_values():
    samples = tuple(
        _sample(at(index), 5.0 if index not in (40,) else 99.0)
        for index in range(100)
    )
    reduced = downsample(samples, 20)
    assert len(reduced) < len(samples)
    assert max(sample.value for sample in reduced) == 99.0, "the one-cycle spike survives"
    assert min(sample.value for sample in reduced) == 5.0
    assert all(a.at <= b.at for a, b in zip(reduced, reduced[1:])), "time order is preserved"


def test_downsample_is_identity_below_the_budget():
    samples = tuple(_sample(at(index), index) for index in range(10))
    assert downsample(samples, 20) == samples


def _sample(moment, value):
    from all_protocol.application.trends import TrendSample
    return TrendSample(moment, value, Quality.GOOD)

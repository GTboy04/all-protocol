import pytest

from all_protocol.application.contracts import Command
from all_protocol.application.schedule_metrics import CycleTiming, ScheduleMetrics, WorkTiming
from all_protocol.application.scheduling import RequestScheduler, Work


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_queue_delay_is_separate_from_execution_and_continuations_keep_admission():
    clock = Clock()
    metrics = ScheduleMetrics()
    scheduler = RequestScheduler(clock=clock, metrics=metrics)
    operation = scheduler.submit((Work(Command(None)), Work(Command(None))))
    clock.now = 2
    first = scheduler.take()
    clock.now = 2.5
    scheduler.complete(first, True)
    clock.now = 3
    second = scheduler.take()
    clock.now = 3.25
    scheduler.complete(second, False)
    assert metrics.snapshot() == (
        WorkTiming(operation.id, "", 0, 2, 2.5, True, 1),
        WorkTiming(operation.id, "", 0, 3, 3.25, False, 1),
    )
    assert scheduler.finished == [(operation.id, False)]


def test_slow_cycle_reports_skips_and_next_cycle_resets_success():
    clock = Clock()
    metrics = ScheduleMetrics()
    scheduler = RequestScheduler(clock=clock, metrics=metrics)
    group = scheduler.start_group("points", (Work(Command(None)),), 1000)
    clock.now = .5
    first = scheduler.take()
    clock.now = 3.2
    scheduler.complete(first, False)
    assert metrics.snapshot()[-1] == CycleTiming(group.id, "points", 0, .5, 3.2, None, 3, False)
    assert scheduler.delay() == pytest.approx(.8)
    clock.now = 4
    second = scheduler.take()
    clock.now = 4.2
    scheduler.complete(second, True)
    assert metrics.snapshot()[-1] == CycleTiming(group.id, "points", 4, 4, 4.2, 3.2, 0, True)


def test_metrics_remain_bounded_with_visible_loss_and_detached_snapshot():
    metrics = ScheduleMetrics(1)
    timing = WorkTiming(1, "", 0, 0, 1, True, 1)
    metrics.record(timing)
    snapshot = metrics.snapshot()
    metrics.record(CycleTiming(1, "g", 0, 0, 1, None, 1, True))
    assert snapshot == (timing,)
    assert len(metrics.snapshot()) == 1
    assert metrics.recorded == {"WorkTiming": 1, "CycleTiming": 1}
    assert metrics.overwritten == {"WorkTiming": 1}
    metrics.reset()
    assert metrics.snapshot() == () and not metrics.recorded and not metrics.overwritten


@pytest.mark.parametrize("capacity", [0, -1, True, 1.5])
def test_invalid_capacity(capacity):
    with pytest.raises(ValueError):
        ScheduleMetrics(capacity)


def test_stopped_cycle_never_claims_whole_cycle_completion():
    metrics = ScheduleMetrics()
    scheduler = RequestScheduler(metrics=metrics)
    scheduler.start_group("g", (Work(Command(None)), Work(Command(None))), 1000)
    first = scheduler.take()
    scheduler.stop_group("g")
    scheduler.complete(first, True)
    assert all(isinstance(r, WorkTiming) for r in metrics.snapshot())

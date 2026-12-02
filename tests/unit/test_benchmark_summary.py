import pytest

from all_protocol.application.schedule_metrics import CycleTiming, ProtocolTiming, WorkTiming
from benchmarks.run import Workload, distribution, summarize


def test_empty_distribution_does_not_invent_zero_latency():
    assert distribution([]) == {"count": 0, "p50": None, "p95": None, "max": None}
    assert distribution(range(1, 21)) == {"count": 20, "p50": 10, "p95": 19, "max": 20}


def test_summary_distinguishes_queue_protocol_cycle_and_warmup_interval():
    records = (
        WorkTiming(1, "", 2, 3, 5, True, 1),
        WorkTiming(2, "g", 2, 4, 5, False, 125),
        ProtocolTiming(1, 1, "read", 3.5, 4, None, False),
        ProtocolTiming(2, 2, "read", 4, 4.5, "请求超时", False),
        CycleTiming(2, "g", 2, 4, 5, 1, 3, False),
    )
    result = summarize(records, window_start=2)
    assert result["manual_wait_ms"]["p95"] == 1000
    assert result["selection_wait_ms"]["p95"] == 2000
    assert result["protocol_ms"]["p95"] == 500
    assert result["cycle_execution_ms"]["p95"] == 1000
    assert result["cycle_interval_ms"]["count"] == 0
    assert result["skipped_cycles"] == 3
    assert result["completed_points"] == 1
    assert result["failed_requests"] == result["timeouts"] == 1


@pytest.mark.parametrize("changes", [{"devices": 0}, {"points": 5001}, {"interval_ms": 100},
                                     {"slow_ms": -1}, {"timeout_ms": 0}, {"manual_interval_ms": True}])
def test_invalid_workloads_fail_before_opening_sockets(changes):
    fields = dict(name="invalid", devices=1, points=1, interval_ms=1000)
    with pytest.raises(ValueError):
        Workload(**(fields | changes))

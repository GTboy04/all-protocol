import asyncio

import pytest

from all_protocol.adapters.modbus_rtu.ports import acquire, release
from benchmarks.protocols import ProtocolWorkload, measure


def test_b5_rtu_frames_remain_serial_and_stations_are_sampled():
    case = ProtocolWorkload("virtual-rs485", "rtu", 4, 200, stations=4)
    run = asyncio.run(measure(case, warmup=.1, duration=.65, capacity=25))
    assert set(run["good_point_updates_by_table"]) == {f"station-{i}" for i in range(1, 5)}
    assert run["schedule"]["summary"]["failed_requests"] == 0
    rtu = run["rtu"]
    assert rtu["counts"]["responses"] >= 4
    for error in ("invalid_crc_or_length", "requests_before_previous_response", "unmatched_responses"):
        assert rtu["counts"].get(error, 0) == 0
    assert rtu["frames"]["recorded"] == rtu["counts"]["requests"] + rtu["counts"]["responses"]
    assert run["event_counts"]["unexpected_samples"] == 0
    assert rtu["ports_closed"]
    for port in ("COM101", "COM102"):
        owner = object()
        acquire(port, owner)
        release(port, owner)


@pytest.mark.parametrize("mode", ("ua-poll", "ua-subscribe"))
def test_b5_ua_distinguishes_polled_samples_from_subscription_notifications(mode):
    case = ProtocolWorkload(mode, mode, 4, 200)
    run = asyncio.run(measure(case, warmup=.4, duration=1.4, capacity=200))
    assert not run["operation_rejections"]
    assert run["event_counts"]["unexpected_samples"] == 0
    assert run["schedule"]["summary"]["failed_requests"] == 0
    ua = run["ua"]
    changes = ua["source_updates"]["records"]
    assert changes
    assert any(item["point"] == 0 and item["value"] == changes[-1]["value"]
               and item["status"] == 0 for item in ua["received_samples"]["records"])
    if mode == "ua-poll":
        assert run["polling_groups_at_end"] == ("ua",)
        assert run["schedule"]["summary"]["cycle_execution_ms"]["count"] >= 2
        assert ua["subscription"] is None
        assert ua["publish_and_health"]["recorded"] == 0
    else:
        assert run["subscription_groups_at_end"] == ("ua",)
        assert run["schedule"]["summary"]["protocol_ms"]["count"] == 0
        assert len(ua["subscription"]["revised_items"]) == case.points
        assert ua["health_at_end"]["alive"]
        assert run["event_counts"]["publishes"] > 0
        assert run["event_counts"]["overflow_flags"] == 0

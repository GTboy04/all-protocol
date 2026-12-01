from dataclasses import FrozenInstanceError
from datetime import datetime
from threading import Event
import threading

import pytest

from all_protocol.application.server_contracts import RequestMetadata, ServerEvent
from all_protocol.storage import ServerStorage
from all_protocol.ui.server_io_bridge import ServerIoBridge
from benchmarks.server import ServerWorkload, measure_servers


def assert_balanced(snapshot):
    assert snapshot.received == sum((snapshot.persisted, snapshot.failed, snapshot.dropped,
                                     snapshot.pending, snapshot.in_flight))


@pytest.mark.parametrize("failure", (False, True))
def test_journal_snapshot_accounts_for_inflight_overload_and_recovery(qt_application, tmp_path, failure):
    entered, release = Event(), Event()
    storage = ServerStorage(tmp_path)
    append = storage.append_events

    def blocked(events):
        entered.set()
        assert release.wait(5)
        if failure:
            raise OSError("Injected disk failure")
        return append(events)

    class Session:
        def __init__(self, emit):
            pass

        async def stop(self):
            pass

    storage.append_events = blocked
    bridge = ServerIoBridge(Session, Session.stop, storage)
    bridge.PENDING_REQUESTS = 4
    batches = []
    bridge.events.connect(batches.append)

    def emit(number):
        bridge._emit(ServerEvent("modbus-tcp", "local", datetime.now(), RequestMetadata("peer", "ok", request_id=number)))

    try:
        emit(1)
        assert entered.wait(2)
        for number in range(2, 12):
            emit(number)
        during = bridge.journal_snapshot()
        assert_balanced(during)
        assert (during.received, during.in_flight, during.pending, during.dropped) == (11, 1, 4, 6)
        assert during.pending_high_water == 4
        with pytest.raises(FrozenInstanceError):
            during.pending = 0
    finally:
        release.set()
        bridge.join()
        bridge._deliver()
    final = bridge.journal_snapshot()
    assert_balanced(final)
    assert (final.persisted, final.failed, final.pending, final.in_flight) == ((0, 5, 0, 0) if failure else (5, 0, 0, 0))
    assert during.persisted == 0  # Captured snapshots do not change afterwards.
    assert len(storage.recent_events()) == (0 if failure else 5)
    assert any("未保存" in batch.error for batch in batches)
    if failure:
        # Queue overflow must not overwrite the simultaneous disk error.
        assert any("未保存" in batch.error and "保存请求日志失败" in batch.error for batch in batches)


@pytest.mark.parametrize("fault", ("none", "blocked", "locked", "disk"))
def test_real_server_benchmark_observes_storage_faults_and_closes_threads(qt_application, fault):
    case = ServerWorkload("test", 2 if fault == "none" else 1, fault=fault,
                          pending_limit=4096 if fault == "none" else 4,
                          request_delay_ms=0 if fault != "none" else 5, points=2)
    result = measure_servers(case, warmup=.05, duration=.7, fault_seconds=.3, capacity=10000, app=qt_application)
    assert result["threads_closed"]
    assert len(set(result["ports"])) == case.instances
    assert result["qt_tick_gap_ms"]["count"] > 0
    assert result["samples"]["recorded"] > 1
    for client in result["clients"]:
        assert client["window_count"] > 5
        assert client["failed"] == 0
    for final in result["journal_closed"]:
        assert final["received"] == final["persisted"] + final["failed"] + final["dropped"]
        assert final["pending"] == final["in_flight"] == 0
        assert final["pending_high_water"] <= case.pending_limit
    journal = result["journal_closed"][0]
    if fault == "disk":
        assert journal["failed"] > 0
        assert any("保存请求日志失败" in key for key in result["delivered"][0])
    elif fault in ("blocked", "locked"):
        assert journal["dropped"] > 0
        assert journal["failed"] == 0
        assert any("未保存" in key for key in result["delivered"][0])
    else:
        assert journal["failed"] == journal["dropped"] == 0
    if fault != "none":
        assert all(result["fault"]["writer_entered"])
        assert result["fault"]["recovered_at"] > result["fault"]["started_at"]


@pytest.mark.parametrize("changes", ({"instances": 0}, {"points": 126}, {"pending_limit": 0},
                                     {"request_delay_ms": True}, {"fault": "unknown"}))
def test_server_workload_rejects_invalid_configuration(changes):
    with pytest.raises(ValueError):
        ServerWorkload(**(dict(name="invalid", instances=1) | changes))


def test_failed_benchmark_start_releases_both_worker_threads(qt_application, monkeypatch):
    async def fail(*_):
        raise OSError("Injected bind failure")

    before = set(threading.enumerate())
    monkeypatch.setattr("benchmarks.server.start_server", fail)
    with pytest.raises(OSError, match="Injected bind failure"):
        measure_servers(ServerWorkload("failure", 1), warmup=0, duration=.1, app=qt_application)
    assert not [thread for thread in threading.enumerate() if thread not in before
                and thread.name in ("protocol-io", "server-journal")]

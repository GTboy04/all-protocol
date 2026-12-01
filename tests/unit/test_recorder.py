"""Recorder: the live event stream in, one recording file out."""

from datetime import datetime, timezone

import pytest

from all_protocol.adapters.modbus_tcp.model import Area, ModbusTarget
from all_protocol.application.contracts import (
    Command,
    ConnectionState,
    DeviceEvent,
    ErrorKind,
    JournalEntry,
    Point,
    ReadUpdate,
    SessionState,
    TableReadUpdate,
    VerificationResult,
    VerificationStatus,
    WriteResult,
    WriteStatus,
)
from all_protocol.application.recorder import Recorder
from all_protocol.application.recording import Recording
from all_protocol.point_tables import PointDefinition, PointTable

AT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
TARGET = ModbusTarget(1, Area.HR, 0, 1)
TABLE = PointTable("t1", "dev", "主表", (PointDefinition("p1", "温度", TARGET),))


def read_update(value=25, *, error=None, detail="", points=True):
    entry = JournalEntry(
        7, AT, "读取", "HR / 0", "0x03", 3, "成功" if error is None else "失败",
        error=error, detail=detail, device_id="dev",
    )
    return ReadUpdate(
        Command(TARGET),
        entry,
        (Point("HR 0", "0", value),) if points and value is not None else None,
        generation=4,
    )


def event(payload, *, generation=4):
    return DeviceEvent("dev", "s1", generation, "run-1", payload)


def state(connection=ConnectionState.ONLINE, *, polling=True):
    return SessionState(connection=connection, polling=polling, device_id="dev", generation=4)


def recorder(tmp_path, name="run.aprec"):
    created = Recorder(tmp_path / name, producer="test", now=AT)
    created.watch("dev", "一号设备", "modbus-tcp", "127.0.0.1:502", (TABLE,), state=state())
    return created


def finish(created):
    created.stop()
    created.close()


def test_a_sample_keeps_the_value_the_device_returned(tmp_path):
    created = recorder(tmp_path)
    created.observe(event(TableReadUpdate("t1", "p1", read_update(25))))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        row = next(iter(recording.samples()))
    assert row.value == 25 and row.quality == "有效"
    assert row.device_id == "dev" and row.table_id == "t1" and row.point_id == "p1"
    assert row.request_id == 7 and row.revision == 1


def test_a_timeout_records_no_value_instead_of_the_last_good_one(tmp_path):
    """The display carries the last good value forward; a recording must not."""
    created = recorder(tmp_path)
    created.observe(event(TableReadUpdate("t1", "p1", read_update(25))))
    created.observe(event(TableReadUpdate("t1", "p1", read_update(None, error=ErrorKind.TIMEOUT,
                                                                 detail="响应超时"))))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        rows = tuple(recording.samples())
    assert rows[0].value == 25
    assert rows[1].value is None, "a timeout must not claim the device still reads 25"
    assert rows[1].quality == "超时" and rows[1].detail == "响应超时"


def test_a_disconnect_opens_a_gap_and_reconnecting_closes_it(tmp_path):
    created = recorder(tmp_path)
    created.observe(event(state(ConnectionState.OFFLINE, polling=False)))
    created.observe(event(state(ConnectionState.ONLINE)))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        gaps = recording.gaps("dev")
        marks = recording.marks("dev")
    assert len(gaps) == 1 and gaps[0].reason == "设备断开" and not gaps[0].open
    assert [mark.kind for mark in marks] == ["连接"]


def test_stopping_polling_while_connected_is_a_gap_not_a_disconnect(tmp_path):
    created = recorder(tmp_path)
    created.observe(event(state(ConnectionState.ONLINE, polling=False)))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        gaps = recording.gaps("dev")
    assert len(gaps) == 1
    assert gaps[0].reason == "停止轮询" and gaps[0].open


def test_a_device_that_is_offline_at_start_begins_with_a_gap(tmp_path):
    created = Recorder(tmp_path / "run.aprec", producer="test", now=AT)
    created.watch("dev", "一号", "modbus-tcp", "127.0.0.1:502", (TABLE,),
                  state=state(ConnectionState.OFFLINE, polling=False))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        gaps = recording.gaps("dev")
    assert [gap.reason for gap in gaps] == ["设备断开"] and gaps[0].open


def test_writes_and_verifications_become_marks(tmp_path):
    created = recorder(tmp_path)
    write = JournalEntry(
        8, AT, "写入", "HR / 0", "0x06", 4, "设备已应答",
        write=WriteResult(WriteStatus.ACKNOWLEDGED, (1,), target=TARGET), device_id="dev",
    )
    check = JournalEntry(
        9, AT, "核对", "HR / 0", "0x03", 3, "回读一致",
        verification=VerificationResult(VerificationStatus.MATCH, "s1", 8, (1,), (1,)), device_id="dev",
    )
    created.observe(event(write))
    created.observe(event(check))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        marks = recording.marks("dev")
    assert [mark.kind for mark in marks] == ["写入", "回读核对"]
    assert "设备已应答" in marks[0].detail
    assert "回读一致" in marks[1].detail


def test_a_failed_polled_read_is_a_sample_not_a_mark(tmp_path):
    """One mark per point per cycle would bury the file; the quality says it."""
    created = recorder(tmp_path)
    failure = JournalEntry(10, AT, "读取", "HR / 0", "0x03", 2000, "失败",
                           error=ErrorKind.TIMEOUT, detail="响应超时", device_id="dev")
    created.observe(event(failure))
    created.observe(event(TableReadUpdate("t1", "p1", read_update(None, error=ErrorKind.TIMEOUT))))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        assert recording.marks("dev") == ()
        assert recording.gaps("dev") == ()
        rows = tuple(recording.samples())
    assert [row.quality for row in rows] == ["超时"]


def test_a_failed_connection_is_a_mark_because_it_has_no_sample(tmp_path):
    created = recorder(tmp_path)
    failure = JournalEntry(11, AT, "连接", "127.0.0.1:502", "connect", 1000, "连接失败",
                           error=ErrorKind.CONNECT, detail="拒绝连接", device_id="dev")
    created.observe(event(failure))
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        marks = recording.marks("dev")
    assert [mark.kind for mark in marks] == ["异常"]
    assert "拒绝连接" in marks[0].detail


def test_watching_twice_records_one_revision_until_the_table_changes(tmp_path):
    created = recorder(tmp_path)
    created.watch("dev", "一号设备", "modbus-tcp", "127.0.0.1:502", (TABLE,), state=state())
    wider = PointTable("t1", "dev", "主表", (
        PointDefinition("p1", "温度", TARGET),
        PointDefinition("p2", "压力", ModbusTarget(1, Area.HR, 2, 1)),
    ))
    created.watch("dev", "一号设备", "modbus-tcp", "127.0.0.1:502", (wider,), state=state())
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        revisions = recording.revisions("dev")
    assert [item.revision for item in revisions] == [1, 2]
    assert len(revisions[1].snapshot["tables"][0]["points"]) == 2


def test_the_file_identifies_its_producer_and_start(tmp_path):
    created = recorder(tmp_path)
    finish(created)

    with Recording(tmp_path / "run.aprec") as recording:
        meta = recording.meta
    assert meta.producer == "test"
    assert meta.started_at == AT.isoformat()
    assert not meta.interrupted

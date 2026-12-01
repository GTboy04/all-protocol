"""Recording format: what a sample is, what a gap is, and what survives a crash."""

from datetime import datetime, timedelta, timezone
from threading import Event
import sqlite3

import pytest

from all_protocol.adapters.modbus_tcp.model import Area, ModbusTarget
from all_protocol.application.contracts import ValueMetadata
from all_protocol.application.recording import (
    GAP_DISCONNECTED,
    GAP_POLL_STOPPED,
    GAP_RECORDER_DROPPED,
    Recording,
    RecordingWriter,
    snapshot_for,
    utc_us,
)
from all_protocol.application.sampling import Quality, Sample
from all_protocol.point_tables import PointDefinition, PointTable
from all_protocol.storage import ConnectionProfile


def sample(value, *, quality=Quality.GOOD, at=None, request_id=1, detail="", metadata=None):
    return Sample(
        "p1",
        raw_value=value,
        sampled_at=at or datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc),
        quality=quality,
        request_id=request_id,
        generation=3,
        detail=detail,
        metadata=metadata,
    )


def writer(tmp_path, name="run.aprec"):
    created = RecordingWriter(tmp_path / name, producer="AllProtocol test")
    created.declare("dev", "一号设备", "modbus-tcp", "127.0.0.1:502", snapshot_for(()))
    return created


def test_a_sample_keeps_its_type_quality_and_number(tmp_path):
    created = writer(tmp_path)
    created.sample("dev", "t1", "p1", sample(7))
    created.sample("dev", "t1", "p2", sample(True))
    created.sample("dev", "t1", "p3", sample("RUN"))
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        rows = {row.point_id: row for row in recording.samples()}

    assert rows["p1"].value == 7 and rows["p1"].quality == "有效"
    assert rows["p2"].value is True
    assert rows["p3"].value == "RUN"
    assert rows["p1"].generation == 3 and rows["p1"].request_id == 1


def test_a_failed_read_is_a_sample_not_a_gap(tmp_path):
    """A timeout is data about a failure, not missing data."""
    created = writer(tmp_path)
    created.sample("dev", "t1", "p1", sample(None, quality=Quality.TIMEOUT, detail="响应超时"))
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        rows = tuple(recording.samples())
        assert len(rows) == 1
        assert rows[0].quality == "超时" and rows[0].detail == "响应超时"
        assert recording.gaps() == ()


def test_declare_writes_a_revision_only_when_the_content_changes(tmp_path):
    created = RecordingWriter(tmp_path / "run.aprec", producer="test")
    first = created.declare("dev", "一号", "modbus-tcp", "127.0.0.1:502", snapshot_for(()))
    again = created.declare("dev", "一号", "modbus-tcp", "127.0.0.1:502", snapshot_for(()))
    table = PointTable("t1", "dev", "主表", (PointDefinition("p1", "温度", ModbusTarget(1, Area.HR, 0, 1)),))
    changed = created.declare("dev", "一号", "modbus-tcp", "127.0.0.1:502", snapshot_for((table,)))
    created.stop()
    created.close()

    assert (first, again, changed) == (1, 1, 2)
    with Recording(tmp_path / "run.aprec") as recording:
        revisions = recording.revisions("dev")
    assert [item.revision for item in revisions] == [1, 2]
    assert revisions[1].snapshot["tables"][0]["points"][0]["name"] == "温度"


def test_a_disconnect_gap_is_closed_with_its_reason(tmp_path):
    created = writer(tmp_path)
    created.open_gap("dev", GAP_DISCONNECTED)
    created.close_gap("dev")
    created.open_gap("dev", GAP_POLL_STOPPED)
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        gaps = recording.gaps("dev")

    assert [gap.reason for gap in gaps] == [GAP_DISCONNECTED, GAP_POLL_STOPPED]
    assert not gaps[0].open and gaps[0].to_us is not None
    assert gaps[1].open, "a gap that never closed means recording stopped while it was open"


def test_a_file_that_was_never_stopped_reads_as_interrupted(tmp_path):
    created = writer(tmp_path)
    created.sample("dev", "t1", "p1", sample(1))
    created.close()  # no stop(): the process did not finish the recording

    with Recording(tmp_path / "run.aprec") as recording:
        assert recording.interrupted
        assert recording.meta.end_reason is None
        assert len(tuple(recording.samples())) == 1


def test_stop_stamps_the_end_and_the_reason(tmp_path):
    created = writer(tmp_path)
    created.stop("用户停止")
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        assert not recording.interrupted
        assert recording.meta.end_reason == "用户停止"
        assert recording.meta.ended_at is not None


def test_queue_overflow_becomes_a_counted_gap(tmp_path, monkeypatch):
    gate = Event()
    original = RecordingWriter._write

    def blocked(self, connection, batch):
        gate.wait(5)
        return original(self, connection, batch)

    monkeypatch.setattr(RecordingWriter, "_write", blocked)
    monkeypatch.setattr(RecordingWriter, "BATCH_ROWS", 1)
    monkeypatch.setattr(RecordingWriter, "QUEUE_ROWS", 4)

    created = writer(tmp_path)
    for number in range(40):
        created.sample("dev", "t1", "p1", sample(number, request_id=number))
    assert created.dropped > 0, "the queue should have refused rows instead of blocking"

    gate.set()
    created.stop()
    created.close()
    dropped = created.dropped

    with Recording(tmp_path / "run.aprec") as recording:
        gaps = [gap for gap in recording.gaps() if gap.reason == GAP_RECORDER_DROPPED]
        assert not recording.interrupted, "a full queue must not swallow the end stamp"
    assert len(gaps) == 1
    assert gaps[0].samples_lost == dropped and gaps[0].known


def test_a_bad_batch_does_not_end_the_writer(tmp_path, monkeypatch):
    original = RecordingWriter._write
    failures = []

    def fail_on_first_sample(self, connection, batch):
        if not failures and any(table == "samples" and params[9] == 1 for table, params in batch):
            failures.append(True)
            raise sqlite3.Error("disk I/O error")
        return original(self, connection, batch)

    monkeypatch.setattr(RecordingWriter, "_write", fail_on_first_sample)
    monkeypatch.setattr(RecordingWriter, "BATCH_ROWS", 1)

    created = writer(tmp_path)
    created.sample("dev", "t1", "p1", sample(1, request_id=1))
    assert created.flush()
    created.sample("dev", "t1", "p1", sample(2, request_id=2))
    assert created.flush(), "a dead writer would make every flush time out"
    created.stop()
    created.close()

    assert created.failed_writes == 1
    with Recording(tmp_path / "run.aprec") as recording:
        assert [row.value for row in recording.samples()] == [2]


def test_metadata_is_kept_for_opc_ua_style_quality(tmp_path):
    created = writer(tmp_path)
    metadata = ValueMetadata(
        status_code=0x80000000,
        status_name="BadCommunicationError",
        quality="Bad",
        source_timestamp=datetime(2026, 12, 1, 11, 59, 58, tzinfo=timezone.utc),
    )
    created.sample("dev", "t1", "p1", sample(None, quality=Quality.BAD, metadata=metadata))
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        row = next(iter(recording.samples()))
    assert row.metadata["quality"] == "Bad"
    assert row.metadata["status_name"] == "BadCommunicationError"
    assert row.metadata["source_timestamp"] == "2026-12-01T11:59:58+00:00"


def test_naive_timestamps_are_read_as_local_but_not_rewritten(tmp_path):
    naive = datetime(2026, 12, 1, 12, 0, 0)
    created = writer(tmp_path)
    created.sample("dev", "t1", "p1", sample(1, at=naive))
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        row = next(iter(recording.samples()))
    assert row.at == "2026-12-01T12:00:00", "the delivered timestamp must stay verbatim"
    assert row.at_us == utc_us(naive)


def test_samples_can_be_filtered_by_point_time_and_quality(tmp_path):
    base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    created = writer(tmp_path)
    for step in range(5):
        created.sample("dev", "t1", "p1", sample(step, at=base + timedelta(seconds=step), request_id=step))
    created.sample("dev", "t1", "p2", sample(None, quality=Quality.TIMEOUT, at=base, request_id=9))
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        windowed = tuple(recording.samples(point_id="p1", since_us=utc_us(base + timedelta(seconds=2))))
        timed_out = tuple(recording.samples(quality="超时"))
        limited = tuple(recording.samples(point_id="p1", limit=2))
        counts = recording.counts()

    assert [row.value for row in windowed] == [2, 3, 4]
    assert [row.point_id for row in timed_out] == ["p2"]
    assert len(limited) == 2
    assert counts["samples"] == 6 and counts["devices"] == 1


def test_csv_export_resolves_names_and_is_excel_readable(tmp_path):
    table = PointTable("t1", "dev", "主表", (PointDefinition("p1", "出口温度", ModbusTarget(1, Area.HR, 0, 1)),))
    created = RecordingWriter(tmp_path / "run.aprec", producer="test")
    created.declare("dev", "一号设备", "modbus-tcp", "127.0.0.1:502", snapshot_for((table,)))
    created.sample("dev", "t1", "p1", sample(23.5))
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        rows = recording.export_csv(tmp_path / "out.csv")

    raw = (tmp_path / "out.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "Excel needs the BOM to detect UTF-8"
    text = raw.decode("utf-8-sig").splitlines()
    assert rows == 1
    assert text[0] == "时间,设备,点表,点位,值,质量,请求号,说明"
    assert "一号设备" in text[1] and "出口温度" in text[1] and "23.5" in text[1]


def test_marks_record_what_a_person_did(tmp_path):
    created = writer(tmp_path)
    created.mark("dev", "写入", "HR 0 = 1，回读一致")
    created.stop()
    created.close()

    with Recording(tmp_path / "run.aprec") as recording:
        marks = recording.marks("dev")
    assert [(mark.kind, mark.detail) for mark in marks] == [("写入", "HR 0 = 1，回读一致")]


def test_a_plain_database_is_refused(tmp_path):
    path = tmp_path / "other.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE something (id INTEGER)")
    connection.commit()
    connection.close()

    with pytest.raises(ValueError, match="不是 AllProtocol 录制文件"):
        Recording(path)


def test_a_missing_file_is_reported_as_unreadable(tmp_path):
    with pytest.raises(OSError):
        Recording(tmp_path / "absent.aprec")


def test_snapshot_keeps_the_address_of_each_point(tmp_path):
    table = PointTable("t1", "dev", "主表", (
        PointDefinition("p1", "温度", ModbusTarget(1, Area.HR, 10, 1)),
    ))
    profile = ConnectionProfile("modbus-tcp", "127.0.0.1:502", {"unit_id": 1}, 1000)
    snapshot = snapshot_for((table,), profile)

    point = snapshot["tables"][0]["points"][0]
    assert point["target"]["offset"] == 10
    assert point["target"]["area"] == "HR"
    assert snapshot["profile"]["endpoint"] == "127.0.0.1:502"

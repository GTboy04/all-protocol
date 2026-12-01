"""JournalWriter contract: batched off-thread appends with explicit ordering."""

from datetime import datetime
from threading import Event

import pytest

from all_protocol import storage
from all_protocol.application.contracts import JournalEntry
from all_protocol.storage import LocalHistory
from all_protocol.ui.journal_writer import JournalWriter


def entry(number=1):
    return JournalEntry(number, datetime(2026, 12, 1, 12, 0, 0), "读取", "HR / 0", "0x03", 1, "成功")


@pytest.fixture
def writer(tmp_path):
    history = LocalHistory(tmp_path)
    created = JournalWriter(history)
    created.history = history
    created.rotations = []
    created.failures = []
    created.rotated.connect(created.rotations.append)
    created.failed.connect(created.failures.append)
    try:
        yield created
    finally:
        created.close()


def test_appends_reach_disk_only_after_a_flush(writer, qt_application):
    for number in range(1, 6):
        writer.append(entry(number))

    assert writer.flush()
    assert writer.written == 5
    assert {item.request_id for item in writer.history.recent_entries()} == set(range(1, 6))


def test_close_drains_everything_that_was_queued(writer):
    for number in range(1, 21):
        writer.append(entry(number))
    writer.close()

    assert len(writer.history.recent_entries()) == 20


def test_rotation_is_reported_with_the_entry_that_caused_it(writer, qt_application, monkeypatch):
    monkeypatch.setattr(storage, "LOG_LIMIT_BYTES", 400)
    writer.append(entry(1))
    assert writer.flush()
    writer.append(entry(2))
    assert writer.flush()
    qt_application.processEvents()

    assert len(writer.rotations) == 1
    assert writer.rotations[0].request_id == 2


def test_a_failed_write_is_reported_and_counted(writer, qt_application, monkeypatch):
    def boom(_entry):
        raise OSError("磁盘已满")

    monkeypatch.setattr(writer.history, "append_entry", boom)
    writer.append(entry())
    assert writer.flush()
    qt_application.processEvents()

    assert writer.failed_writes == 1
    assert writer.failures == ["无法保存本地请求日志"]


def test_the_queue_is_bounded_and_reports_drops(tmp_path, monkeypatch):
    gate = Event()
    history = LocalHistory(tmp_path)
    original = history.append_entry

    def blocked(item):
        gate.wait(5)
        return original(item)

    monkeypatch.setattr(history, "append_entry", blocked)
    monkeypatch.setattr(JournalWriter, "PENDING_ENTRIES", 4)
    created = JournalWriter(history)
    try:
        for number in range(20):
            created.append(entry(number))
        assert created.dropped >= 10
    finally:
        gate.set()
        created.close()


def test_appends_after_close_are_dropped_not_raised(writer):
    writer.close()
    writer.append(entry())

    assert writer.dropped == 1


def test_one_unexpected_error_does_not_kill_the_writer(tmp_path, qt_application):
    """An unsupported target type used to end the thread and stall every flush."""
    history = LocalHistory(tmp_path)
    original = history.append_entry

    def reject_bad_target(item):
        if item.request_id == 2:
            raise ValueError("编码失败：目标类型不支持")
        return original(item)

    history.append_entry = reject_bad_target
    created = JournalWriter(history)
    created.failures = []
    created.failed.connect(created.failures.append)
    try:
        created.append(entry(1))
        created.append(entry(2))
        created.append(entry(3))
        assert created.flush()
        assert created._thread.is_alive()

        created.append(entry(4))
        assert created.flush(), "a dead writer would make every flush time out"
        assert created.failed_writes == 1
        assert {item.request_id for item in history.recent_entries()} == {1, 3, 4}
    finally:
        created.close()
    qt_application.processEvents()
    assert created.failures == ["无法保存本地请求日志"]

"""Offline recording view: the file has to explain itself, gaps included."""

from datetime import datetime, timezone

import pytest
from PySide6.QtWidgets import QFileDialog

from all_protocol.application.recording import RecordingWriter, snapshot_for
from all_protocol.application.sampling import Quality, Sample
from all_protocol.point_tables import PointDefinition, PointTable
from all_protocol.ui.recording_dialog import RecordingDialog

AT = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def sample(value, *, quality=Quality.GOOD, offset=0, detail=""):
    return Sample("p1", raw_value=value, sampled_at=AT.replace(second=offset), quality=quality, detail=detail)


def build(tmp_path, *, interrupted=False, with_gap=True):
    path = tmp_path / "view.aprec"
    writer = RecordingWriter(path, producer="AllProtocol test", now=AT)
    snapshot = {"tables": [{"id": "t1", "name": "主表", "points": [{"id": "p1", "name": "出口温度"}]}]}
    writer.declare("a", "一号设备", "modbus-tcp", "127.0.0.1:502", snapshot)
    writer.declare("b", "二号设备", "s7", "127.0.0.1:102", snapshot)
    writer.sample("a", "t1", "p1", sample(20.5))
    writer.sample("a", "t1", "p1", sample(21.0, offset=1))
    writer.sample("b", "t1", "p1", sample(None, quality=Quality.TIMEOUT, offset=1, detail="响应超时"))
    if with_gap:
        writer.open_gap("b", "设备断开")
    if not interrupted:
        writer.stop("用户停止")
    writer.close()
    return path


def test_the_dialog_shows_counts_and_filters_by_device(tmp_path, qt_application):
    dialog = RecordingDialog(build(tmp_path))
    try:
        assert dialog.model.rowCount() == 3
        assert "设备 2 台" in dialog.summary.text()
        assert "样本 3 条" in dialog.summary.text()

        dialog.device_filter.setCurrentIndex(dialog.device_filter.findData("a"))
        assert dialog.model.rowCount() == 2
        assert "显示 2 条" in dialog.note.text()

        dialog.quality_filter.setCurrentIndex(dialog.quality_filter.findData("超时"))
        dialog.device_filter.setCurrentIndex(dialog.device_filter.findData(None))
        assert dialog.model.rowCount() == 1
    finally:
        dialog.done(0)


def test_an_unfinished_file_says_so(tmp_path, qt_application):
    dialog = RecordingDialog(build(tmp_path, interrupted=True))
    try:
        assert "未收尾" in dialog.summary.text()
        assert "没有收尾" in dialog.warning.text()
        assert "缺口" in dialog.warning.text()
    finally:
        dialog.done(0)


def test_a_finished_file_still_reports_its_gaps(tmp_path, qt_application):
    dialog = RecordingDialog(build(tmp_path))
    try:
        assert "未收尾" not in dialog.summary.text()
        assert "设备断开" in dialog.warning.text()
        assert "未闭合" in dialog.warning.text()
    finally:
        dialog.done(0)


def test_export_writes_only_the_filtered_rows(tmp_path, qt_application, monkeypatch):
    dialog = RecordingDialog(build(tmp_path))
    out = tmp_path / "filtered.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", staticmethod(lambda *args, **kwargs: (str(out), "")))
    try:
        dialog.device_filter.setCurrentIndex(dialog.device_filter.findData("a"))
        dialog._export()
        assert "已导出 2 条" in dialog.note.text()
    finally:
        dialog.done(0)

    lines = out.read_bytes().decode("utf-8-sig").splitlines()
    assert lines[0] == "时间,设备,点表,点位,值,质量,请求号,说明"
    assert len(lines) == 3, "header plus the two rows of device a"
    assert all("一号设备" in line for line in lines[1:])


def test_a_broken_file_is_refused_with_a_message(tmp_path, qt_application):
    path = tmp_path / "broken.aprec"
    path.write_bytes(b"not a database")
    with pytest.raises((ValueError, OSError)):
        RecordingDialog(path)


def test_snapshot_helper_still_matches_what_the_dialog_expects():
    """The dialog resolves names from the snapshot, so its shape is a contract."""
    table = PointTable("t1", "a", "主表", (PointDefinition("p1", "出口温度", None),))
    snapshot = snapshot_for((table,))
    point = snapshot["tables"][0]["points"][0]
    assert point["name"] == "出口温度"

"""Offline view of one recording file: what was captured, and what is missing."""

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableView,
    QVBoxLayout, QWidget,
)

from ..application.recording import Recording


class SampleModel(QAbstractTableModel):
    """Read-only table over a bounded slice of recorded samples."""

    HEADERS = ("时间", "设备", "点位", "值", "质量", "说明")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = []

    def set_rows(self, rows):
        self.beginResetModel()
        self._rows = list(rows)
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role != Qt.ItemDataRole.DisplayRole:
            return None
        row = self._rows[index.row()]
        column = index.column()
        if column == 0:
            return row.at.replace("T", " ")[:23]
        if column == 1:
            return row.device_id
        if column == 2:
            return row.point_id
        if column == 3:
            return "" if row.value is None else str(row.value)
        if column == 4:
            return row.quality
        return row.detail


class RecordingDialog(QDialog):
    """Browse one recording, then hand it over as CSV."""

    LIMIT = 5000

    def __init__(self, path, parent: QWidget | None = None):
        super().__init__(parent)
        self.recording = Recording(path)
        self.setWindowTitle(f"录制文件 · {self.recording.path.name}")
        self.resize(920, 620)
        self._build()
        self._load_devices()
        self._reload()

    # -- layout ----------------------------------------------------------

    def _build(self):
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        self.warning = QLabel()
        self.warning.setTextFormat(Qt.TextFormat.PlainText)
        self.warning.setWordWrap(True)
        self.warning.setObjectName("feedback")
        layout.addWidget(self.warning)

        filters = QHBoxLayout()
        self.device_filter = QComboBox()
        self.point_filter = QComboBox()
        self.quality_filter = QComboBox()
        for label, widget in (("设备", self.device_filter), ("点位", self.point_filter), ("质量", self.quality_filter)):
            filters.addWidget(QLabel(label))
            filters.addWidget(widget)
        filters.addStretch()
        layout.addLayout(filters)

        self.model = SampleModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(SampleModel.HEADERS) - 1, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        self.note = QLabel()
        self.note.setObjectName("resultContext")
        layout.addWidget(self.note)

        buttons = QHBoxLayout()
        self.export_button = QPushButton("导出 CSV…")
        self.export_button.clicked.connect(self._export)
        close_button = QPushButton("关闭")
        close_button.clicked.connect(self.accept)
        buttons.addStretch()
        buttons.addWidget(self.export_button)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        self.device_filter.currentIndexChanged.connect(self._device_changed)
        self.point_filter.currentIndexChanged.connect(self._reload)
        self.quality_filter.currentIndexChanged.connect(self._reload)

    def _load_devices(self):
        self.device_filter.blockSignals(True)
        self.device_filter.addItem("全部设备", None)
        for device in self.recording.devices():
            self.device_filter.addItem(device.name, device.device_id)
        self.device_filter.blockSignals(False)
        self.quality_filter.blockSignals(True)
        self.quality_filter.addItem("全部质量", None)
        for quality in self.recording.qualities():
            self.quality_filter.addItem(quality, quality)
        self.quality_filter.blockSignals(False)
        self._load_points()

    def _load_points(self):
        device_id = self.device_filter.currentData()
        self.point_filter.blockSignals(True)
        self.point_filter.clear()
        self.point_filter.addItem("全部点位", None)
        for point_id, name in self.recording.point_names(device_id).items():
            self.point_filter.addItem(name, point_id)
        self.point_filter.blockSignals(False)

    def _device_changed(self):
        self._load_points()
        self._reload()

    # -- content ---------------------------------------------------------

    def _reload(self):
        filters = self._filters()
        rows = list(self.recording.samples(limit=self.LIMIT, **filters))
        self.model.set_rows(rows)
        counts = self.recording.counts()
        shown = f"显示 {len(rows)} 条" if len(rows) < self.LIMIT else f"仅显示前 {self.LIMIT} 条"
        self.note.setText(f"{shown}，文件内共 {counts['samples']} 条样本；导出包含筛选后的全部记录")
        self._update_summary(counts)

    def _filters(self) -> dict:
        filters = {}
        if (device_id := self.device_filter.currentData()) is not None:
            filters["device_id"] = device_id
        if (point_id := self.point_filter.currentData()) is not None:
            filters["point_id"] = point_id
        if (quality := self.quality_filter.currentData()) is not None:
            filters["quality"] = quality
        return filters

    def _update_summary(self, counts):
        meta = self.recording.meta
        span = self.recording.span()
        lines = [
            f"生产者：{meta.producer}",
            f"开始：{meta.started_at.replace('T', ' ')[:19]}",
            f"结束：{meta.ended_at.replace('T', ' ')[:19] if meta.ended_at else '未收尾'}",
            f"设备 {counts['devices']} 台 · 样本 {counts['samples']} 条 · 缺口 {counts['gaps']} 处 · 标记 {counts['marks']} 条",
        ]
        if span is not None:
            seconds = (span[1] - span[0]) / 1_000_000
            lines.append(f"样本时间跨度：{seconds:.1f} 秒")
        self.summary.setText("\n".join(lines))
        self._update_warning()

    def _update_warning(self):
        messages = []
        if self.recording.interrupted:
            messages.append("这份录制没有收尾，末尾可能缺少数据（程序异常退出或文件被中断）。")
        gaps = self.recording.gaps()
        open_gaps = [gap for gap in gaps if gap.open]
        if gaps:
            reasons = "、".join(sorted({gap.reason for gap in gaps}))
            messages.append(f"存在 {len(gaps)} 处缺口（{reasons}）")
        if open_gaps:
            messages.append(f"其中 {len(open_gaps)} 处未闭合，说明录制在这些缺口期间停止。")
        lost = sum(gap.samples_lost for gap in gaps if gap.samples_lost)
        if lost:
            messages.append(f"记录器丢弃了约 {lost} 条样本。")
        self.warning.setText("\n".join(messages))

    def _export(self):
        suggested = str(self.recording.path.with_suffix(".csv"))
        path, _ = QFileDialog.getSaveFileName(self, "导出 CSV", suggested, "CSV (*.csv)")
        if not path:
            return
        try:
            rows = self.recording.export_csv(path, **self._filters())
        except OSError as error:
            self.note.setText(f"导出失败：{error}")
            return
        self.note.setText(f"已导出 {rows} 条到 {path}")

    # -- lifecycle -------------------------------------------------------

    def done(self, result):
        self.recording.close()
        super().done(result)

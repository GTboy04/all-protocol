"""Live trend chart, drawn by hand because QtCharts is not in PySide6-Essentials.

The data layer (:mod:`all_protocol.application.trends`) owns the semantics:
what a hole is, what a bad sample is, how compression keeps extremes.  This
module only draws what it is given - segments as lines, bad samples as
markers, the time and value ranges as axes - and re-reads the buffer on a
timer so the chart moves while the operator watches.
"""

from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from ..application.sampling import Quality
from ..application.trends import Key, TrendBuffer, downsample
from .style import colors

#: Chart line colours, readable against both the light and the dark surface.
_SERIES_LIGHT = ("#c93a3a", "#1f6fb4", "#c07617", "#5e8c3a", "#7d5ba6", "#a05a44", "#c05f9a", "#0e8ba8")
_SERIES_DARK = ("#ff8a80", "#82b1ff", "#ffd180", "#a5d680", "#ce93d8", "#c48b7a", "#f48fb1", "#80deea")

_REFRESH_MS = 300
_AXIS_FONT_PIXELS = 10
#: Visible history, in seconds.  Deliberately shorter than the 600-sample
#: buffer at a 1 s poll: the buffer keeps 10 minutes, the axis shows 2, so a
#: future window selector needs no new buffering.
_WINDOW_SECONDS = 120


class TrendCanvas(QWidget):
    """Paints every subscribed series of one :class:`TrendBuffer`."""

    def __init__(self, buffer: TrendBuffer, parent=None) -> None:
        super().__init__(parent)
        self.buffer = buffer
        self.setMinimumHeight(240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self._hover_x: int | None = None

    # -- painting --------------------------------------------------------

    def paintEvent(self, event):
        dark = self._dark()
        palette = colors(dark)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        axis_font = QFont(self.font())
        axis_font.setPixelSize(_AXIS_FONT_PIXELS)
        painter.setFont(axis_font)
        metrics = QFontMetrics(axis_font)
        plot = self.rect().adjusted(_MARGIN_LEFT, _MARGIN_TOP, -_MARGIN_RIGHT, -_MARGIN_BOTTOM)
        if plot.width() <= 2 or plot.height() <= 2:
            return
        painter.fillRect(self.rect(), self.palette().color(QPalette.ColorRole.Base))
        keys = self.buffer.subscribed()
        span = self.buffer.span()
        if not keys or span is None:
            painter.setPen(QColor(palette["secondary"]))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "订阅点位后开始绘制趋势")
            return
        low, high = self._range(keys)
        start_us, end_us = self._window(span)
        self._grid(painter, palette, metrics, plot, low, high, start_us, end_us)
        series_colors = _SERIES_DARK if dark else _SERIES_LIGHT
        for index, key in enumerate(keys):
            color = QColor(series_colors[index % len(series_colors)])
            self._draw_series(painter, palette, plot, key, color, low, high, start_us, end_us)
        self._hover(painter, palette, metrics, plot, keys, low, high, start_us, end_us)

    def _window(self, span) -> tuple[int, int]:
        """Time axis in epoch microseconds: a fixed window whose right edge is now.

        A right edge that tracks the newest sample would freeze the chart when
        a device stops answering, and a frozen chart looks exactly like a
        steady one.  Anchoring to the clock leaves empty space instead, so a
        stopped device reads as "no data since then".  Short histories still
        start at their first sample rather than stretching three points across
        the pane.

        Epoch microseconds, not datetimes: journal timestamps in this codebase
        are naive local time while adapters that carry a zone are aware, and
        comparing the two raises.  ``timestamp()`` resolves both correctly.
        """
        now_us = int(datetime.now().timestamp() * 1_000_000)
        end_us = max(_us(span[1]), now_us)
        return (min(end_us - _WINDOW_SECONDS * 1_000_000, _us(span[0])), end_us)

    def _range(self, keys) -> tuple[float, float]:
        values = [sample.value for key in keys for sample in self.buffer.series(key)
                  if sample.value is not None]
        low, high = (min(values), max(values)) if values else (0.0, 1.0)
        if low == high:
            pad = abs(low) * 0.1 or 1.0
            low, high = low - pad, high + pad
        else:
            pad = (high - low) * 0.08
            low, high = low - pad, high + pad
        return low, high

    def _grid(self, painter, palette, metrics, plot, low, high, start_us: int, end_us: int):
        grid = QColor(palette["secondary"])
        grid.setAlpha(48)
        grid_pen = QPen(grid)
        grid_pen.setWidthF(0.8)
        painter.setPen(grid_pen)
        label_pen = QPen(QColor(palette["secondary"]))
        for row in range(_GRID_ROWS + 1):
            y = plot.top() + round(plot.height() * row / _GRID_ROWS)
            painter.drawLine(plot.left(), y, plot.right(), y)
            value = high - (high - low) * row / _GRID_ROWS
            label = self._format_value(value)
            painter.setPen(label_pen)
            painter.drawText(max(2, plot.left() - metrics.horizontalAdvance(label) - 6),
                             y + metrics.height() // 2, label)
            painter.setPen(grid_pen)
        for column in range(_GRID_COLUMNS + 1):
            x = plot.left() + round(plot.width() * column / _GRID_COLUMNS)
            painter.drawLine(x, plot.top(), x, plot.bottom())
        painter.setPen(label_pen)
        width_us = end_us - start_us
        for column in range(_GRID_COLUMNS + 1):
            x = plot.left() + round(plot.width() * column / _GRID_COLUMNS)
            moment = datetime.fromtimestamp((start_us + width_us * column / _GRID_COLUMNS) / 1_000_000)
            label = moment.strftime("%H:%M:%S")
            left = min(max(x - metrics.horizontalAdvance(label) // 2, 2),
                       self.width() - metrics.horizontalAdvance(label) - 2)
            painter.drawText(left, plot.bottom() + 14, label)

    def _draw_series(self, painter, palette, plot, key, color, low, high, start_us, end_us):
        width_us = end_us - start_us or 1

        def x_of(at: datetime) -> int:
            return plot.left() + round((_us(at) - start_us) * plot.width() / width_us)

        def y_of(value: float) -> int:
            return plot.bottom() - round((value - low) / (high - low) * plot.height())

        budget = max(4, plot.width() // 2)
        pen = QPen(color)
        pen.setWidthF(1.6)
        painter.setPen(pen)
        for segment in self.buffer.segments(key):
            points = downsample(segment, budget)
            path = [(x_of(sample.at), y_of(sample.value)) for sample in points]
            for (x1, y1), (x2, y2) in zip(path, path[1:]):
                painter.drawLine(x1, y1, x2, y2)
        # Bad attempts stay visible: a hole with a marker says "it failed",
        # a hole alone could be mistaken for "nothing was asked".
        marker_pen = QPen(QColor(palette["secondary"]))
        marker_pen.setWidthF(1.2)
        painter.setPen(marker_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for sample in self.buffer.series(key):
            if sample.quality is not Quality.GOOD or sample.value is None:
                x = x_of(sample.at)
                painter.drawLine(x - 3, plot.bottom() - 3, x + 3, plot.bottom() + 3)
                painter.drawLine(x - 3, plot.bottom() + 3, x + 3, plot.bottom() - 3)
        series = self.buffer.series(key)
        if series and series[-1].value is not None:
            painter.setPen(pen)
            painter.setBrush(color)
            painter.drawEllipse(x_of(series[-1].at) - 3, y_of(series[-1].value) - 3, 6, 6)

    def _hover(self, painter, palette, metrics, plot, keys, low, high, start_us, end_us):
        if self._hover_x is None or self._hover_y is None:
            return
        if not (plot.left() <= self._hover_x <= plot.right() and plot.top() <= self._hover_y <= plot.bottom()):
            return
        hover_pen = QPen(QColor(palette["secondary"]))
        hover_pen.setStyle(Qt.PenStyle.DotLine)
        painter.setPen(hover_pen)
        x = int(self._hover_x)
        painter.drawLine(x, plot.top(), x, plot.bottom())
        width_us = end_us - start_us or 1
        hover_us = start_us + (x - plot.left()) * width_us / plot.width()
        lines = [datetime.fromtimestamp(hover_us / 1_000_000).strftime("%H:%M:%S")]
        for key in keys:
            series = self.buffer.series(key)
            if not series:
                continue
            closest = min(series, key=lambda sample: abs(_us(sample.at) - hover_us))
            value = "—" if closest.value is None else self._format_value(closest.value)
            suffix = f" {closest.quality.value}" if closest.quality is not Quality.GOOD else ""
            lines.append(f"{key[2]}: {value}{suffix}")
        painter.setPen(QPen(QColor(palette["text"])))
        painter.drawText(plot.left() + 6, plot.top() + metrics.height(), "   ".join(lines))

    def mouseMoveEvent(self, event):
        position = event.position()
        self._hover_x, self._hover_y = position.x(), position.y()
        self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self._hover_x = self._hover_y = None
        self.update()
        super().leaveEvent(event)

    def _dark(self) -> bool:
        app = QApplication.instance()
        if app is None or app.property("highContrast"):
            return False
        return app.styleHints().colorScheme() == Qt.ColorScheme.Dark

    @staticmethod
    def _format_value(value: float) -> str:
        return f"{value:g}"


def _us(moment: datetime) -> int:
    """Epoch microseconds; a naive datetime is read as local time."""
    return int(moment.timestamp() * 1_000_000)


_MARGIN_LEFT, _MARGIN_RIGHT = 64, 12
_MARGIN_TOP, _MARGIN_BOTTOM = 14, 22
_GRID_ROWS, _GRID_COLUMNS = 4, 6


class TrendPane(QWidget):
    """Subscribe points to the trend buffer and watch them move."""

    def __init__(self, buffer: TrendBuffer, *, devices, tables_for, points_for, parent=None) -> None:
        """``devices() -> [(id, name)]``, ``tables_for(device_id) -> [(id, name)]``,
        ``points_for(device_id, table_id) -> [(id, name)]``."""
        super().__init__(parent)
        self.buffer = buffer
        self._devices, self._tables_for, self._points_for = devices, tables_for, points_for
        self._names: dict[Key, str] = {}
        self._device_signature: tuple = ()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        picker = QHBoxLayout()
        self.device_box = QComboBox()
        self.device_box.setAccessibleName("趋势设备")
        self.table_box = QComboBox()
        self.table_box.setAccessibleName("趋势点表")
        self.point_box = QComboBox()
        self.point_box.setAccessibleName("趋势点位")
        for box in (self.device_box, self.table_box, self.point_box):
            box.setMinimumContentsLength(12)
            box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            picker.addWidget(box)
        self.add_button = QPushButton("加入趋势")
        self.add_button.setToolTip("趋势绘制设备返回的原始值，与点表的「原始值」列一致")
        self.add_button.clicked.connect(self._add)
        picker.addWidget(self.add_button)
        picker.addStretch()
        layout.addLayout(picker)
        self.legend = QWidget()
        self.legend_layout = QVBoxLayout(self.legend)
        self.legend_layout.setContentsMargins(4, 4, 4, 4)
        self.legend_layout.setSpacing(2)
        layout.addWidget(self.legend)
        self.canvas = TrendCanvas(buffer)
        layout.addWidget(self.canvas, 1)
        self.device_box.currentIndexChanged.connect(self._fill_tables)
        self.table_box.currentIndexChanged.connect(self._fill_points)
        self._fill_devices()
        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(self._refresh)
        self._timer.start()

    # -- picker -----------------------------------------------------------

    def _fill_devices(self):
        previous = self.device_box.currentData()
        entries = tuple(self._devices())
        self._device_signature = entries
        self.device_box.blockSignals(True)
        self.device_box.clear()
        for device_id, name in entries:
            self.device_box.addItem(name, device_id)
        if previous is not None:
            restored = self.device_box.findData(previous)
            self.device_box.setCurrentIndex(max(restored, 0))
        self.device_box.blockSignals(False)
        self._fill_tables()

    def refresh_devices(self):
        """Rebuild the device list only when the project's devices changed."""
        if tuple(self._devices()) == self._device_signature:
            return
        self._fill_devices()

    def _fill_tables(self):
        self.table_box.blockSignals(True)
        self.table_box.clear()
        device_id = self.device_box.currentData()
        if device_id:
            for table_id, name in self._tables_for(device_id):
                self.table_box.addItem(name or table_id, table_id)
        self.table_box.blockSignals(False)
        self._fill_points()

    def _fill_points(self):
        self.point_box.blockSignals(True)
        self.point_box.clear()
        device_id = self.device_box.currentData()
        table_id = self.table_box.currentData()
        if device_id and table_id:
            for point_id, name in self._points_for(device_id, table_id):
                self.point_box.addItem(name or point_id, point_id)
        self.point_box.blockSignals(False)

    def _add(self):
        device_id, table_id, point_id = (self.device_box.currentData(), self.table_box.currentData(),
                                         self.point_box.currentData())
        if not all((device_id, table_id, point_id)):
            return
        key = (device_id, table_id, point_id)
        if not self.buffer.subscribe(key):
            return
        device_name = self.device_box.currentText()
        point_name = self.point_box.currentText()
        self._names[key] = f"{device_name} · {point_name}"
        self._rebuild_legend()

    # -- legend -----------------------------------------------------------

    def _rebuild_legend(self):
        while self.legend_layout.count():
            item = self.legend_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                # deleteLater alone leaves the old row parented and visible
                # until the event loop runs, so repeated adds would stack rows.
                widget.hide()
                widget.deleteLater()
        dark = self.canvas._dark()
        series_colors = _SERIES_DARK if dark else _SERIES_LIGHT
        for index, key in enumerate(self.buffer.subscribed()):
            row = QHBoxLayout()
            color = QColor(series_colors[index % len(series_colors)])
            swatch = QFrame()
            swatch.setFixedSize(14, 8)
            swatch.setStyleSheet(f"background: {color.name()}; border: 0;")
            row.addWidget(swatch)
            name = QLabel(self._names.get(key, " · ".join(key)))
            name.setMinimumWidth(120)
            row.addWidget(name)
            value = QLabel("—")
            value.setObjectName("trendValue")
            row.addWidget(value, 1)
            remove = QPushButton("移除")
            remove.setFixedWidth(52)
            remove.clicked.connect(lambda _=False, bound=key: self._remove(bound))
            row.addWidget(remove)
            holder = QWidget()
            holder.setLayout(row)
            self.legend_layout.addWidget(holder)
        self._refresh()

    def _remove(self, key: Key):
        self.buffer.unsubscribe(key)
        self._names.pop(key, None)
        self._rebuild_legend()

    def forget_device(self, device_id: str) -> None:
        """Drop every series of a removed device and rebuild the legend."""
        self.buffer.forget_device(device_id)
        self._names = {key: name for key, name in self._names.items() if key[0] != device_id}
        self._rebuild_legend()

    def _refresh(self):
        subscribed = self.buffer.subscribed()
        for index in range(self.legend_layout.count()):
            holder = self.legend_layout.itemAt(index).widget()
            if holder is None:
                continue
            value_label = holder.findChild(QLabel, "trendValue")
            if value_label is None:
                continue
            if index >= len(subscribed):
                value_label.setText("—")
                continue
            series = self.buffer.series(subscribed[index])
            if not series:
                value_label.setText("—")
                continue
            last = series[-1]
            text = "—" if last.value is None else f"{last.value:g}"
            if last.quality is not Quality.GOOD:
                text += f" · {last.quality.value}"
            value_label.setText(text)
        self.canvas.update()

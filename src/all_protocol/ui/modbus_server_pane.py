from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QMessageBox, QSplitter, QTabBar, QVBoxLayout,
)

from ..adapters.modbus_tcp.model import RULES, Area, data_types
from ..adapters.modbus_tcp.server import ValuesChanged
from ..adapters.modbus_tcp.server_model import ModbusServerTarget, ServerPlan, Station
from ..adapters.modbus_tcp.values import DataType, RegisterOrder
from ..application.scenario_model import ScenarioEvent
from ..application.server_contracts import ListenerState, ListenerUpdate, RequestMetadata, ServerEvent, StationsChanged
from ..modbus_points import append_station_points, export_station_points, import_station_points
from ..point_tables import IMPORT_LIMIT_BYTES
from ..storage import _replace_file
from .main_window import Rows, _heading, _panel, _table
from .modbus_tcp_form import order_picker
from .server_pane import ServerPane
from .widgets import (EditDialog, configure_point_reordering, point_sort_picker,
                      reordered_points, set_point_reordering_enabled, spinbox)
from ..application.binary import bit_pattern
from .bit_inspector import BitReading, show_bit_inspector
from .bit_definitions_editor import BitDefinitionsEditor


def _display(value):
    return "—" if value is None else str(value)


def _value_text(data_type, value):
    if value is not None and data_type == DataType.BOOL:
        return "开" if value else "关"
    return _display(value)


def _value_field(data_type, value, parse=None):
    if data_type == DataType.BOOL:
        field = QComboBox()
        field.addItems(("关", "开"))
        field.setCurrentIndex(value)
        return field, field.currentIndex
    field = QLineEdit(str(int(value)) if isinstance(value, bool) else str(value))
    read = parse if parse is not None else data_type.parse
    return field, lambda: read(field.text())


def _request_row(event: ServerEvent):
    time = event.time.strftime("%m-%d %H:%M:%S")
    entry = event.payload
    if isinstance(entry, ScenarioEvent):
        return (time, "场景引擎", str(entry.unit_id), "场景", "—", "—", entry.result)
    if not isinstance(entry, RequestMetadata):
        return (time, "—", "—", "—", "—", "—", entry.result)
    details = dict(entry.details)
    function = details.get("function")
    return (time, entry.peer or "—", _display(details.get("unit_id")),
            f"0x{function:02X}" if type(function) is int else "—", _display(details.get("offset")),
            _display(details.get("count")), entry.result)


class ModbusServerPane(ServerPane):
    default_plan_type = ServerPlan
    max_unit_id = 255
    independent_stations = True

    def __init__(self, bridge, storage):
        super().__init__(bridge, storage, self.default_plan_type())
        self._active_stations = frozenset()
        self._station_pending = False
        self._current = {}
        self._point_rows = {}
        self._stations = ()
        self._build()
        self._load()

    def _build(self):
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 10, 16, 12)
        body.addWidget(self._settings())

        self.station_list = QListWidget()
        self.station_list.setAccessibleName("从站")
        self.station_list.setObjectName("serverStations")
        station_panel, station_layout = _panel()
        station_layout.addWidget(_heading("从站"))
        station_layout.addWidget(self.station_list)
        station_panel.setMinimumWidth(232)
        station_actions = QHBoxLayout()
        self.add_station = self._button(station_actions, "新增", lambda: self._edit_station(True))
        self.edit_station = self._button(station_actions, "编辑", lambda: self._edit_station(False))
        self.remove_station = self._button(station_actions, "删除", self._delete_station)
        station_layout.addLayout(station_actions)
        copy_actions = QHBoxLayout()
        self.copy_station = self._button(copy_actions, "复制从站…", self._copy_station)
        station_layout.addLayout(copy_actions)
        if self.independent_stations:
            runtime_actions = QHBoxLayout()
            self.start_station = self._button(runtime_actions, "启动所选从站", lambda: self._control_station(True))
            self.stop_station = self._button(runtime_actions, "停止所选从站", lambda: self._control_station(False))
            station_layout.addLayout(runtime_actions)

        point_panel, point_layout = _panel()
        point_toolbar = QHBoxLayout()
        point_toolbar.addWidget(_heading("点位 · 0 基偏移"))
        point_toolbar.addStretch()
        point_toolbar.addWidget(QLabel("排序"))
        self.point_sort = point_sort_picker()
        point_toolbar.addWidget(self.point_sort)
        point_layout.addLayout(point_toolbar)
        self.area_tabs = QTabBar()
        for area in Area:
            self.area_tabs.addTab(area.value)
            self.area_tabs.setTabData(self.area_tabs.count() - 1, area.value)
        point_layout.addWidget(self.area_tabs)
        self.points = Rows(("偏移", "名称", "类型", "初始值", "当前值"), self._point_row, (0, 3, 4), (0, 3, 4))
        self.point_table = _table(self.points)
        configure_point_reordering(self.point_table, self._move_point)
        self.point_table.setAccessibleName("点位")
        self.point_table.horizontalHeader().setStretchLastSection(False)
        self.point_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        point_layout.addWidget(self.point_table, 1)
        transfer_actions = QHBoxLayout()
        self.import_points = self._button(transfer_actions, "导入点位…", self._import_points)
        self.export_points = self._button(transfer_actions, "导出点位…", self._export_points)
        transfer_actions.addStretch()
        point_layout.addLayout(transfer_actions)
        point_actions = QHBoxLayout()
        self.add_point = self._button(point_actions, "添加点位", lambda: self._edit_point("add"))
        self.batch_points = self._button(point_actions, "批量添加", lambda: self._edit_point("batch"))
        self.edit_point = self._button(point_actions, "编辑", lambda: self._edit_point("edit"))
        self.remove_point = self._button(point_actions, "删除", self._delete_point)
        point_actions.addStretch()
        self.bit_button = self._button(point_actions, "位查看…", lambda: show_bit_inspector(self, self._bit_reading))
        self.edit_value = self._button(point_actions, "修改当前值", self._edit_current)
        self.reset_selected = self._add_reset_selected_button(point_actions)
        self.plan_controls = (self.save, self.add_station, self.edit_station, self.remove_station, self.copy_station,
                              self.import_points, self.export_points,
                              self.add_point, self.batch_points, self.edit_point, self.remove_point)
        point_layout.addLayout(point_actions)
        config = QSplitter(Qt.Orientation.Horizontal)
        config.addWidget(station_panel)
        config.addWidget(point_panel)
        config.setSizes([240, 820])
        config.setChildrenCollapsible(False)

        journal = self._journal_panel(
            ("时间", "来源客户端", "Unit ID", "功能码", "偏移", "数量", "结果"),
            _request_row, (2, 3, 4, 5), (1, 2, 3, 4, 5),
        )
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(config)
        splitter.addWidget(journal)
        splitter.setSizes([400, 240])
        body.addWidget(splitter, 1)
        self.station_list.currentRowChanged.connect(self._show_points)
        self.area_tabs.currentChanged.connect(self._show_points)
        self.point_sort.currentIndexChanged.connect(self._sort_changed)
        self.point_table.selectionModel().currentRowChanged.connect(self._refresh)

    def _load_points(self, plan):
        self._stations = plan.stations
        self._show_stations(0)

    def _plan(self):
        return self.default_plan_type(self.host.text().strip(), self.port.value(), self._stations)

    def scene_groups(self):
        return tuple((station.unit_id, f"Unit {station.unit_id} · {station.name}") for station in self._stations)

    def selected_scene_group(self):
        if self._station is not None:
            return self._station.unit_id
        remembered = getattr(self, "_scene_group", None)
        if any(station.unit_id == remembered for station in self._stations):
            return remembered
        return self._station.unit_id if self._station else None

    def remember_scene_group(self, group):
        self._scene_group = group
        row = next((i for i, station in enumerate(self._stations) if station.unit_id == group), -1)
        if row >= 0 and row != self.station_list.currentRow():
            self.station_list.setCurrentRow(row)

    def set_scenario_extensions(self, unit_id, extensions):
        if self.state != ListenerState.STOPPED or not self.independent_stations:
            raise ValueError("请停止 Modbus TCP 服务后配置扩展")
        stations = tuple(replace(station, extensions=extensions) if station.unit_id == unit_id else station
                         for station in self._stations)
        replace(self._plan(), stations=stations).validate()
        self._stations = stations
        self._refresh()

    def set_simulation_rule(self, target, rule):
        index = self.point_table.currentIndex()
        stations = list(self._stations)
        row = next(i for i, station in enumerate(stations) if station.unit_id == target.unit_id)
        station = stations[row]
        points = tuple(replace(point, simulation=rule) if (point.area, point.offset) == (target.area, target.offset)
                       else point for point in station.points)
        stations[row] = replace(station, points=points)
        self._stations = tuple(stations)
        self._show_points()
        if index.isValid():
            self.point_table.selectRow(index.row())

    @property
    def _station(self):
        row = self.station_list.currentRow()
        return self._stations[row] if 0 <= row < len(self._stations) else None

    @property
    def _area(self):
        return Area(self.area_tabs.tabData(self.area_tabs.currentIndex()))

    @property
    def _point(self):
        index = self.point_table.currentIndex()
        return self.points.items[index.row()] if index.isValid() else None

    def _show_stations(self, row):
        self.station_list.blockSignals(True)
        self.station_list.clear()
        for station in self._stations:
            label = f"Unit {station.unit_id}  ·  {station.name}" if station.name else f"Unit {station.unit_id}"
            self.station_list.addItem(label)
        self._station_labels()
        self.station_list.setCurrentRow(min(row, len(self._stations) - 1))
        self.station_list.blockSignals(False)
        self._show_points()

    def _show_points(self, *_):
        station = self._station
        points = tuple(p for p in station.points if p.area == self._area) if station else ()
        mode = self.point_sort.currentData()
        if mode != "created":
            points = tuple(sorted(points, key=lambda point: point.offset, reverse=mode == "address_desc"))
        self._point_rows = {address: row for row, point in enumerate(points) for address in point.addresses}
        self.points.reset(points)
        self._refresh()

    def _move_point(self, source, destination):
        if not self.point_table.verticalHeader().sectionsMovable() or self._station is None:
            return
        station = self._station
        points = reordered_points(station.points, self.points.items, source, destination)
        if points == station.points:
            return
        selected = self.points.items[source]
        self._stations = tuple(replace(item, points=points) if item is station else item for item in self._stations)
        self._show_points()
        self.point_table.selectRow(self.points.items.index(selected))

    def _sort_changed(self, *_):
        selected = self._point
        self._show_points()
        if selected is not None and selected in self.points.items:
            self.point_table.selectRow(self.points.items.index(selected))

    def _point_row(self, point):
        running = self._station_running()
        current = self._current_value(point) if running else None
        address = str(point.offset) if len(point.addresses) == 1 else f"{point.offset}–{point.addresses[-1]}"
        return (address, point.name or "—", str(point.value_type),
                _value_text(point.value_type, point.initial), _value_text(point.value_type, current))

    def _current_value(self, point):
        defaults = point.encode(point.initial)
        unit = self._station.unit_id
        words = tuple(self._current.get((unit, point.area, address), word)
                      for address, word in zip(point.addresses, defaults, strict=True))
        return point.decode(words)

    def _bit_reading(self):
        point = self._point
        if point is None:
            return None
        running = self._station_running()
        value = self._current_value(point) if running else point.initial
        label = f"Unit {self._station.unit_id} · {point.area}[{point.offset}] · {point.name}"
        stopped = "从站未启动" if self.independent_stations else "服务已停止"
        source = "当前值" if running else f"配置初始值（{stopped}）"
        return BitReading(label, bit_pattern(value, str(point.value_type)),
                          f"{source}：{value}",
                          point.bit_definitions, str(point.value_type))

    def _edit_station(self, adding):
        original = None if adding else self._station
        used = {station.unit_id for station in self._stations if station is not original}
        default = original.unit_id if original else next((unit for unit in range(1, self.max_unit_id + 1) if unit not in used), 1)
        unit_id = spinbox(1, self.max_unit_id, default)
        name = QLineEdit(original.name if original else "")

        def commit():
            if unit_id.value() in used:
                raise ValueError(f"Unit ID {unit_id.value()} 已存在")
            row = len(self._stations) if adding else self.station_list.currentRow()
            station = (replace(original, unit_id=unit_id.value(), name=name.text().strip()) if original
                       else Station(unit_id.value(), name.text().strip()))
            if original and original.unit_id != station.unit_id:
                station = replace(station, extensions=tuple(replace(e, enabled=False, checked_digest="") for e in station.extensions))
            self._stations = self._stations[:row] + (station,) + self._stations[row + 1:]
            self._show_stations(row)

        dialog = EditDialog(self, "新增从站" if adding else "编辑从站", commit)
        dialog.form.addRow("Unit ID", unit_id)
        dialog.form.addRow("名称（可选）", name)
        dialog.exec()

    def _delete_station(self):
        station = self._station
        message = f"删除 Unit {station.unit_id} 及其 {len(station.points)} 个点位、{len(station.extensions)} 个扩展？"
        if QMessageBox.question(self, "删除从站", message) != QMessageBox.StandardButton.Yes:
            return
        row = self.station_list.currentRow()
        self._stations = self._stations[:row] + self._stations[row + 1:]
        self._show_stations(row)

    def _copy_station(self):
        source = self._station
        if source is None or self.state != ListenerState.STOPPED:
            return
        used = {station.unit_id for station in self._stations}
        unit_id = spinbox(1, self.max_unit_id, next((unit for unit in range(1, self.max_unit_id + 1) if unit not in used), 1))
        name = QLineEdit(source.name + " 副本" if source.name else "")

        def commit():
            plan = self._plan().copy_station(source.unit_id, unit_id.value(), name.text().strip())
            self._stations = plan.stations
            self._show_stations(len(self._stations) - 1)

        dialog = EditDialog(self, "复制从站", commit)
        dialog.form.addRow("源从站", QLabel(f"Unit {source.unit_id} · {len(source.points)} 个点位（全部数据区）"))
        dialog.form.addRow("目标 Unit ID", unit_id)
        dialog.form.addRow("名称（可选）", name)
        dialog.form.addRow(QLabel("复制点位定义、初始值和场景规则。复制后请保存方案或应用到项目。"))
        dialog.exec()
        dialog.deleteLater()

    def _import_points(self):
        station = self._station
        if station is None or self.state != ListenerState.STOPPED:
            return
        selected, _ = QFileDialog.getOpenFileName(self, "导入点位到当前从站", "", "点位配置 (*.json *.csv)")
        if not selected:
            return
        try:
            path = Path(selected)
            with path.open("rb") as stream:
                contents = stream.read(IMPORT_LIMIT_BYTES + 1)
            if len(contents) > IMPORT_LIMIT_BYTES:
                raise ValueError("点位文件超过 10 MiB")
            points = import_station_points(contents.decode("utf-8-sig"), csv_format=path.suffix.lower() == ".csv")
            updated = append_station_points(station, points)
        except (OSError, ValueError) as error:
            self._feedback(f"导入失败 · {error}")
            return
        if not points:
            self._feedback("文件没有点位，未修改当前从站。")
            return
        message = (f"向 Unit {station.unit_id} 追加 {len(points)} 个点位（全部数据区），"
                   f"导入后共 {len(updated.points)} 个。\n保留现有点位，导入后请保存方案或应用到项目。")
        if QMessageBox.question(self, "确认导入点位", message,
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self._replace_station(updated)
            self._feedback(f"已导入 {len(points)} 个点位，请保存方案或应用到项目。")

    def _export_points(self):
        station = self._station
        if station is None:
            return
        selected, selected_filter = QFileDialog.getSaveFileName(
            self, "导出当前从站全部点位", f"unit-{station.unit_id}-points.json", "JSON (*.json);;CSV (*.csv)")
        if not selected:
            return
        path = Path(selected)
        if not path.suffix:
            path = path.with_suffix(".csv" if selected_filter.startswith("CSV") else ".json")
        try:
            csv_format = path.suffix.lower() == ".csv"
            contents = export_station_points(station, csv_format=csv_format)
            _replace_file(path, contents.encode("utf-8-sig" if csv_format else "utf-8"))
            self._feedback(f"已导出 Unit {station.unit_id} 的 {len(station.points)} 个点位（配置初始值）。")
        except (OSError, ValueError) as error:
            self._feedback(f"导出失败 · {error}")

    def _replace_station(self, station):
        station.validate()
        row = self.station_list.currentRow()
        self._stations = self._stations[:row] + (station,) + self._stations[row + 1:]
        self._show_points()

    def _edit_point(self, mode):
        station, area = self._station, self._area
        original = self._point if mode == "edit" else None
        batch = mode == "batch"
        offset = spinbox(0, 65535, original.offset if original else 0)
        count = spinbox(1, 65536, 1)
        name = QLineEdit(original.name if original else "")
        types = QComboBox()
        for data_type in data_types(area):
            types.addItem(data_type.value, data_type.value)
        if original:
            types.setCurrentIndex(types.findData(original.value_type.value))
        order = order_picker(original.order if original else RegisterOrder.BIG)

        def selected_type():
            return DataType(types.currentData())

        bit_definitions = BitDefinitionsEditor(lambda: str(selected_type()), original.bit_definitions if original else ())

        initial, get_initial = _value_field(
            selected_type(), original.initial if original else 0, lambda text: selected_type().parse(text))

        def commit():
            points = tuple(point for point in station.points if point is not original)
            updated = replace(station, points=points).add_points(
                area, offset.value(), count.value(), get_initial(), "" if batch else name.text().strip(),
                selected_type(), RegisterOrder(order.currentData()))
            added = tuple(replace(point, bit_definitions=bit_definitions.definitions)
                          for point in updated.points[len(points):])
            updated = replace(updated, points=points + added)
            updated.validate()
            if original is not None:
                edited = replace(updated.points[-1], simulation=original.simulation)
                updated = replace(updated, points=tuple(edited if p is original else p for p in station.points))
                if edited.simulation is not None:
                    replace(self._saved_plan, stations=(updated,)).validate()
            self._replace_station(updated)
            self.point_table.selectRow(self._point_rows[offset.value()])

        dialog = EditDialog(self, {"add": "新增点位", "batch": "批量添加点位", "edit": "编辑点位"}[mode], commit)
        dialog.form.addRow("从站 / 数据区", QLabel(f"Unit {station.unit_id}  ·  {RULES[area].label} {area}"))
        dialog.form.addRow("数据类型", types)
        if selected_type() != DataType.BOOL:
            dialog.form.addRow("寄存器顺序", order)
        dialog.form.addRow("起始偏移（0 基）" if batch else "偏移（0 基）", offset)
        if batch:
            dialog.form.addRow("点位数量", count)
        else:
            dialog.form.addRow("名称（可选）", name)
        preview = QLabel()

        def show_range():
            end = offset.value() + count.value() * selected_type().words - 1
            preview.setText(str(end) if end == offset.value() else f"{offset.value()}–{end}")

        dialog.form.addRow("占用地址", preview)
        for field in (offset, count):
            field.valueChanged.connect(show_range)
        types.currentIndexChanged.connect(show_range)
        show_range()
        dialog.form.addRow("初始值", initial)
        dialog.form.addRow("逐位定义", bit_definitions)
        dialog.exec()

    def _delete_point(self):
        station, point = self._station, self._point
        try:
            self._replace_station(replace(station, points=tuple(p for p in station.points if p is not point)))
        except ValueError as error:
            self._feedback(f"无法删除点位 · {error}")

    def _edit_current(self):
        point, station = self._point, self._station
        key = station.unit_id, point.area, point.offset
        field, get_value = _value_field(point.value_type, self._current_value(point))

        def commit():
            value = get_value()
            point.encode(value)
            self.bridge.submit(self.bridge.session.edit_current(ModbusServerTarget(*key), value))

        dialog = EditDialog(self, "修改当前值", commit)
        dialog.form.addRow("点位", QLabel(f"Unit {station.unit_id}  ·  {point.area} / {point.offset}"))
        dialog.form.addRow("当前值", field)
        dialog.exec()

    def _state_changed(self):
        if self.state == ListenerState.STOPPED:
            self._active_stations = frozenset()
            self._station_pending = False
            self._current.clear()
        self._station_labels()
        if self.state in (ListenerState.LISTENING, ListenerState.STOPPED):
            self._update_point_cells(0, len(self.points.items) - 1)

    def _runtime_changed(self, event):
        if isinstance(event, StationsChanged):
            self._active_stations = event.active
            self._station_pending = False
            self._station_labels()
            self._update_point_cells(0, len(self.points.items) - 1)
            self._refresh()
        elif isinstance(event, ValuesChanged):
            for offset, value in enumerate(event.values, event.offset):
                self._current[event.unit_id, event.area, offset] = value
            if self._station and self._station.unit_id == event.unit_id and self._area == event.area:
                rows = {self._point_rows[address] for address in range(event.offset, event.offset + len(event.values))
                        if address in self._point_rows}
                if rows:
                    self._update_point_cells(min(rows), max(rows))

    def _update_point_cells(self, first, last):
        if last >= first:
            self.points.dataChanged.emit(self.points.index(first, 4), self.points.index(last, 4))

    def _refresh(self, *_):
        idle, running = self._refresh_listener()
        set_point_reordering_enabled(self.point_table, idle and self.point_sort.currentData() == "created",
                                     "停止服务并选择「自定义顺序」后，可拖动左侧行号排序。")
        self.add_station.setEnabled(idle)
        for control in (self.edit_station, self.remove_station, self.add_point, self.batch_points, self.import_points):
            control.setEnabled(idle and self._station is not None)
        self.copy_station.setEnabled(idle and self._station is not None and len(self._stations) < self.max_unit_id)
        self.export_points.setEnabled(self._station is not None)
        for control in (self.edit_point, self.remove_point):
            control.setEnabled(idle and self._point is not None)
        self.edit_value.setEnabled(running and self._station_running() and self._point is not None)
        self.reset_selected.setEnabled(self.edit_value.isEnabled())
        if self.independent_stations:
            selected = self._station
            active = selected is not None and selected.unit_id in self._active_stations
            available = selected is not None and (idle or running) and not self._station_pending
            self.start_station.setEnabled(available and not active)
            self.stop_station.setEnabled(available and running and active)
            self.listen.setText("停止服务" if running or self.state == ListenerState.STOPPING else "启动全部从站")

    def _station_running(self):
        return (self.state in (ListenerState.LISTENING, ListenerState.STOPPING)
                and (not self.independent_stations or
                     self._station is not None and self._station.unit_id in self._active_stations))

    def _selected_point_target(self):
        point, station = self._point, self._station
        return ModbusServerTarget(station.unit_id, point.area, point.offset) if point and station else None

    def _station_labels(self):
        if not self.independent_stations:
            return
        for row, station in enumerate(self._stations):
            label = f"Unit {station.unit_id}"
            if station.name:
                label += f"  ·  {station.name}"
            status = "运行中" if station.unit_id in self._active_stations else "已停止"
            self.station_list.item(row).setText(f"{label}  ·  {status}")

    def _control_station(self, active):
        station = self._station
        if station is None or self._station_pending:
            return
        self._feedback("")
        if self.state == ListenerState.STOPPED and active:
            self.state = ListenerState.STARTING
            self.bridge.submit(self.bridge.session.start(self._plan(), stations=frozenset({station.unit_id})))
        elif self.state == ListenerState.LISTENING:
            self._station_pending = True
            self.bridge.submit(self.bridge.session.set_station_active(station.unit_id, active))
        self._refresh()

    def _handle_event(self, event):
        if isinstance(event.payload, ListenerUpdate):
            self._station_pending = False
        super()._handle_event(event)

from dataclasses import replace
import socket
from time import monotonic

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from all_protocol.adapters.modbus_rtu.client import ModbusRtuClient
from all_protocol.adapters.modbus_rtu.model import ModbusRtuTarget, ModbusRtuTcpTarget
from all_protocol.adapters.modbus_rtu.server_model import RtuTcpServerPlan
from all_protocol.adapters.modbus_rtu.tcp_client import ModbusRtuTcpClient
from all_protocol.adapters.modbus_tcp.model import Area
from all_protocol.adapters.modbus_tcp.server_model import Station
from all_protocol.application.contracts import ConnectionState, ProtocolRegistration
from all_protocol.application.server_contracts import ListenerState
from all_protocol.point_tables import (
    PointDefinition, PointTable, export_points_csv, export_table_json, import_points_csv, import_table_json,
)
from all_protocol.project import Project, ProjectSimulator, ProjectWorkspace, ProjectFile
from all_protocol.ui.main_window import DesktopProtocol
from all_protocol.ui.modbus_rtu_form import ModbusRtuForm, ModbusRtuTcpForm
from all_protocol.ui.role_window import RoleWindow


def test_rtu_forms_and_project_workspace_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    protocol = DesktopProtocol(ProtocolRegistration("modbus-rtu", "Modbus RTU", ModbusRtuClient, True), ModbusRtuForm)
    home = RoleWindow((protocol,), tmp_path / "local")
    home.workspace = ProjectWorkspace(Project("RTU desktop"))
    home._refresh_project()
    home._open_client()
    try:
        window = home.project_window
        client = window.client
        assert not client.configuration_profiles()
        form = client._form
        form.connection.serial_port.setCurrentText("com5")
        form.connection.baudrate.setValue(19200)
        fields = form.profile_fields()
        form.restore_profile(fields)
        assert form.connection_config()[1] == "COM5"
        assert isinstance(form.target(), ModbusRtuTarget)
        assert form.query.unit.maximum() == 247
        pane = window._panes["modbus-rtu"][2]
        pane.serial.serial_port.setCurrentText("COM6")
        pane.serial.baudrate.setValue(38400)
        assert "未保存" in pane.dirty.text()
        assert pane.listen.isVisibleTo(pane)  # serial controls must not hide listener actions
        pane.save.click()
        project = home._snapshot()
        assert project.devices[0].profile.endpoint == "COM5"
        assert project.rtu.serial_port == "COM6" and project.rtu.baudrate == 38400
        file = ProjectFile()
        path = tmp_path / "desktop.allprotocol"
        file.save(project, path)
        assert file.open(path) == project
    finally:
        home.join()
        app.processEvents()
        home.workspace = None
        home.close()
        home.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_rtu_tcp_desktop_connects_and_saves_point_table(tmp_path, qt_application):
    def wait_for(condition):
        deadline = monotonic() + 6
        while not condition() and monotonic() < deadline:
            QTest.qWait(10)
        assert condition()

    key = "modbus-rtu-tcp"
    protocol = DesktopProtocol(ProtocolRegistration(key, "Modbus RTU over TCP", ModbusRtuTcpClient, True),
                               ModbusRtuTcpForm)
    home = RoleWindow((protocol,), tmp_path / "local")
    home.workspace = ProjectWorkspace(Project("RTU over TCP desktop"))
    try:
        home._open_client()
        window, client = home.project_window, home.project_window.client
        form = client._form
        assert form.connection.port.value() == 1503
        assert form.query.unit.maximum() == 247
        assert isinstance(form.target(), ModbusRtuTcpTarget)
        assert not client.configuration_profiles()

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        plan = RtuTcpServerPlan(port=port, stations=(Station(1).add_points(Area.HR, 0, 1, 42),))
        pane = window.servers.add_simulator(ProjectSimulator("rtu-tcp-server", "测试模拟端", key, plan))
        pane.listen.click()
        wait_for(lambda: pane.state == ListenerState.LISTENING)

        form.connection.host.setText(plan.host)
        form.connection.port.setValue(port)
        form.query.count.setValue(1)
        fields = form.profile_fields()
        form.restore_profile(fields)
        assert form.profile_fields() == fields
        client.connection_button.click()
        wait_for(lambda: client._state.connection == ConnectionState.ONLINE)
        client.read_button.click()
        wait_for(lambda: bool(client.results.items))
        assert client.results.items[0].value == 42

        point = PointDefinition("status", "状态", form.target())
        table = PointTable("test-table", client._active_device_id, "RTU over TCP 点表", (point,))
        home.workspace.project = home.workspace.project.with_table(table)
        assert import_points_csv(export_points_csv((point,)), key) == (point,)
        imported = import_table_json(export_table_json(table, key), key, table.device_id)
        assert imported.points[0].target == point.target
        file = ProjectFile()
        path = tmp_path / "rtu-tcp-desktop.allprotocol"
        project = home._snapshot()
        file.save(project, path)
        assert file.open(path) == project
    finally:
        home.join()
        qt_application.processEvents()
        home.workspace = None
        home.close()
        home.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

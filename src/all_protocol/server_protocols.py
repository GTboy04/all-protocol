from .adapters.modbus_rtu.server_adapter import RtuServerAdapter
from .adapters.modbus_rtu.tcp_server import RtuTcpServerAdapter
from .storage import RtuServerStorage, RtuTcpServerStorage
from .ui.modbus_rtu_server_pane import ModbusRtuServerPane, ModbusRtuTcpServerPane
from .adapters.opcua.server_adapter import UaServerAdapter
from .storage import UaServerStorage
from .ui.opcua_server_pane import UaServerPane
from .adapters.modbus_tcp.server_adapter import ModbusServerAdapter
from .adapters.s7.server_adapter import S7ServerAdapter
from .application.server_contracts import ServerCapability, ServerRegistration
from .storage import S7ServerStorage, ServerStorage
from .ui.modbus_server_pane import ModbusServerPane
from .ui.s7_server_pane import S7ServerPane
from .ui.server_workbench import DesktopServerProtocol


_RUNTIME_VALUES = frozenset({ServerCapability.READ_CURRENT, ServerCapability.WRITE_CURRENT})

SERVER_PROTOCOLS = (
    DesktopServerProtocol(
        ServerRegistration("modbus-tcp", "Modbus TCP", ModbusServerAdapter, _RUNTIME_VALUES | {ServerCapability.STATION_CONTROL},
                           lambda plan: plan.simulation_points(configured_only=True), lambda plan: plan.scenario_bindings(),
                           reset_points=lambda plan: plan.simulation_points()),
        ModbusServerPane, ServerStorage, project_field="modbus",
    ),
    DesktopServerProtocol(
        ServerRegistration("s7", "Siemens S7", S7ServerAdapter, _RUNTIME_VALUES,
                           lambda plan: plan.simulation_points(configured_only=True),
                           reset_points=lambda plan: plan.simulation_points()),
        S7ServerPane, S7ServerStorage, project_field="s7",
    ),
    DesktopServerProtocol(
        ServerRegistration("modbus-rtu", "Modbus RTU", RtuServerAdapter, _RUNTIME_VALUES,
                           lambda plan: plan.simulation_points(configured_only=True),
                           reset_points=lambda plan: plan.simulation_points()),
        ModbusRtuServerPane, RtuServerStorage, project_field="rtu",
    ),
    DesktopServerProtocol(
        ServerRegistration("opcua", "OPC UA（模拟）", UaServerAdapter, _RUNTIME_VALUES,
                           lambda plan: plan.simulation_points(configured_only=True),
                           reset_points=lambda plan: plan.simulation_points()),
        UaServerPane, UaServerStorage, project_field="ua",
    ),
    DesktopServerProtocol(
        ServerRegistration("modbus-rtu-tcp", "Modbus RTU over TCP", RtuTcpServerAdapter, _RUNTIME_VALUES,
                           lambda plan: plan.simulation_points(configured_only=True),
                           reset_points=lambda plan: plan.simulation_points()),
        ModbusRtuTcpServerPane, RtuTcpServerStorage,
    ),
)

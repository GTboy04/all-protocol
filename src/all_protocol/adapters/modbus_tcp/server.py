import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from time import monotonic

from pymodbus.constants import ExcCodes
from pymodbus.exceptions import ModbusIOException
from pymodbus.framer import FramerType
from pymodbus.pdu import ExceptionResponse
from pymodbus.server import ModbusTcpServer
from pymodbus.server.base import ModbusBaseServer
from pymodbus.server.requesthandler import ServerRequestHandler

from ...application.contracts import ErrorKind, Value
from ...application.faults import FaultAction, FaultOperation
from .model import RULES, Area
from .server_model import ServerPlan
from .server_model import ModbusServerTarget
from ...application.scenario_model import PointCommit


READ_AREAS = {rule.read_code: area for area, rule in RULES.items()}
WRITE_AREAS = {code: area for area, rule in RULES.items() for code in rule.write_codes or ()}
AREAS = READ_AREAS | WRITE_AREAS
SINGLE_WRITES = {rule.write_codes[0] for rule in RULES.values() if rule.write_codes}
MULTI_WRITES = WRITE_AREAS.keys() - SINGLE_WRITES


@dataclass(frozen=True, slots=True)
class ValuesChanged:
    unit_id: int
    area: Area
    offset: int
    values: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ServerRequest:
    time: datetime
    peer: str
    unit_id: int | None
    function: int | None
    offset: int | None
    count: int | None
    result: str
    rx: bytes = b""
    tx: bytes = b""
    elapsed_ms: int | None = None
    error: ErrorKind | None = None


class RuntimeValues:
    """Sparse zero-based datastore. Access stays on the server's asyncio loop."""

    def __init__(self, plan: ServerPlan, changed: Callable[[ValuesChanged], None], committed=None):
        self.stations = {
            station.unit_id: {
                (point.area, address): word
                for point in station.points
                for address, word in zip(point.addresses, point.encode(point.initial), strict=True)
            }
            for station in plan.stations
        }
        self.points = {
            (station.unit_id, point.area, point.offset): point
            for station in plan.stations for point in station.points
        }
        self._address_points = {
            (unit, area, address): (unit, area, offset)
            for (unit, area, offset), point in self.points.items() for address in point.addresses
        }
        self.active = set(self.stations)
        self.changed = changed
        self.committed = committed
        self.sequence = 0

    async def async_getValues(self, device_id, func_code, address, count=1):
        station = self.stations[device_id]
        area = AREAS[func_code]
        try:
            return [station[area, index] for index in range(address, address + count)]
        except KeyError:
            return ExcCodes.ILLEGAL_ADDRESS

    async def async_setValues(self, device_id, func_code, address, values):
        return self.set_values(device_id, WRITE_AREAS[func_code], address, tuple(map(int, values)))

    def set_values(self, unit_id: int, area: Area, offset: int, values: tuple[int, ...]):
        station = self.stations.get(unit_id)
        if station is None:
            return ExcCodes.GATEWAY_NO_RESPONSE
        keys = [(area, index) for index in range(offset, offset + len(values))]
        if any(key not in station for key in keys):
            return ExcCodes.ILLEGAL_ADDRESS
        self.commit(((unit_id, area, offset, values),))
        return None

    def commit(self, batches):
        affected_keys = (dict.fromkeys(self._address_points[unit, area, address]
                                      for unit, area, offset, values in batches
                                      for address in range(offset, offset + len(values))) if self.committed else {})
        affected = {key: self.points[key] for key in affected_keys}

        def value(key, point):
            unit, area, _ = key
            return point.decode(tuple(self.stations[unit][area, address] for address in point.addresses))

        before = {key: value(key, point) for key, point in affected.items()}
        # All batches were encoded and validated by the caller; no callbacks until the entire batch is stored.
        for unit, area, offset, values in batches:
            self.stations[unit].update(((area, offset + index), word) for index, word in enumerate(values))
        changes = tuple((ModbusServerTarget(*key), before[key], value(key, point)) for key, point in affected.items())
        for unit, area, offset, values in batches:
            self.changed(ValuesChanged(unit, area, offset, values))
        self.sequence += 1
        if self.committed is not None:
            self.committed(PointCommit(self.sequence, changes))


class _Connection(ServerRequestHandler):
    incomplete_frame = "残缺的 Modbus TCP 报文"

    def __init__(self, server):
        super().__init__(server, None, None, None)
        self.rejecting = False
        self.requests: set[asyncio.Task] = set()

    def connection_made(self, transport):
        if self.is_closing:
            transport.close()
            return
        super().connection_made(transport)

    def data_received(self, data: bytes):
        if self.rejecting:
            return
        # Trace complete ADUs. Transport chunks may contain partial or multiple requests.
        data = self.recv_buffer + data
        cursor = 0
        frames = []
        while len(data) - cursor >= 6:
            size = int.from_bytes(data[cursor + 4:cursor + 6], "big")
            if data[cursor + 2:cursor + 4] != b"\x00\x00" or not 2 <= size <= 254:
                self.rejecting = True
                break
            end = cursor + 6 + size
            if end > len(data):
                break
            frames.append(data[cursor:end])
            cursor = end
        self.recv_buffer = b"" if self.rejecting else data[cursor:]
        for frame in frames:
            self._track(self._process(frame))
        if self.rejecting:
            self._track(self._reject(data[cursor:]))

    def _track(self, request):
        task = self.loop.create_task(request)
        self.server.requests.add(task)
        task.add_done_callback(self.server.requests.discard)
        self.requests.add(task)
        task.add_done_callback(self.requests.discard)

    def _peer(self):
        host, port = self.transport.get_extra_info("peername")[:2]
        return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"

    def connection_lost(self, exc):
        if self.transport is not None and self.recv_buffer:
            self.server.record(ServerRequest(datetime.now(), self._peer(), None, None, None, None,
                                             self.incomplete_frame, self.recv_buffer, error=ErrorKind.RESPONSE))
        for task in self.requests:
            task.cancel()
        super().connection_lost(exc)

    async def _process(self, rx: bytes, *, rtu=False):
        if self.transport is None:
            return
        source = self._peer()
        started = monotonic()
        transaction = 0 if rtu else int.from_bytes(rx[:2], "big")
        unit, function = rx[:2] if rtu else rx[6:8]
        pdu = rx[1:-2] if rtu else rx[7:]
        offset = int.from_bytes(pdu[1:3], "big") if function in AREAS and len(pdu) >= 3 else None
        count = (1 if function in SINGLE_WRITES else int.from_bytes(pdu[3:5], "big")
                 if function in AREAS and len(pdu) >= 5 else None)

        def record(result, tx=b"", error=None):
            self.server.record(ServerRequest(datetime.now(), source, unit, function, offset, count, result,
                                             rx, tx, round((monotonic() - started) * 1000), error))

        hit = None
        if function in AREAS and self.server.fault is not None:
            operation = FaultOperation.READ if function in READ_AREAS else FaultOperation.WRITE
            hit = self.server.fault(operation)
        action = hit.rule.action if hit else None
        if action == FaultAction.DISCONNECT:
            record("故障注入 · 主动断开", error=ErrorKind.DISCONNECTED)
            self.close()
            return
        if action == FaultAction.EXCEPTION:
            response = ExceptionResponse(function, ExcCodes.ILLEGAL_VALUE)
        else:
            response = await self.server.respond(unit, pdu)
        if action == FaultAction.DELAY:
            try:
                await hit.wait()
            except asyncio.CancelledError:
                record("故障注入 · 延迟应答中止", error=ErrorKind.DISCONNECTED)
                raise
        if self.transport is None:
            record("应答发送前连接中断", error=ErrorKind.DISCONNECTED)
            return
        response.dev_id = unit
        response.transaction_id = transaction
        tx = self.framer.buildFrame(response)
        self.send(tx)
        result = f"异常 0x{response.exception_code:02X}" if response.isError() else "成功"
        if hit is not None:
            result = f"故障注入 · {action} · {result}"
        record(result, tx, ErrorKind.PROTOCOL if response.isError() else None)

    async def _reject(self, invalid: bytes):
        if self.transport is not None:
            self.server.record(ServerRequest(datetime.now(), self._peer(), None, None, None, None,
                                             "无效的 MBAP 报文头", invalid, error=ErrorKind.RESPONSE))
            self.close()


class TcpServer(ModbusTcpServer):
    framer_type = FramerType.SOCKET

    def __init__(self, plan: ServerPlan, changed, record, fault=None, committed=None):
        super().__init__([], address=(plan.host, plan.port), framer=self.framer_type)
        # Use PyModbus PDU datastore operations with exact Unit IDs and sparse bit addresses.
        self.context = RuntimeValues(plan, changed, committed)
        self.record = record
        self.fault = fault
        self.requests: set[asyncio.Task] = set()

    def callback_new_connection(self):
        return _Connection(self)

    async def bind(self):
        self.is_listener = True
        host, port = self.comm_params.source_address
        # Report the socket error to the UI and keep the listening port exclusive on Windows.
        self.transport = await self.loop.create_server(self.handle_new_connection, host, port, reuse_address=False)

    async def shutdown(self):
        listener = self.transport
        requests = tuple(self.requests)
        for task in requests:
            task.cancel()
        await super().shutdown()
        if requests:
            await asyncio.gather(*requests, return_exceptions=True)
        if listener is not None:
            await listener.wait_closed()
        if ModbusBaseServer.active_server is self:
            ModbusBaseServer.active_server = None

    async def respond(self, unit: int, pdu: bytes):
        code = pdu[0]
        if code not in AREAS:
            return ExceptionResponse(code, ExcCodes.ILLEGAL_FUNCTION)
        if unit not in self.context.active:
            return ExceptionResponse(code, ExcCodes.GATEWAY_NO_RESPONSE)
        if code in MULTI_WRITES:
            limit = RULES[WRITE_AREAS[code]].write_limit
            if len(pdu) < 6 or not 1 <= int.from_bytes(pdu[3:5], "big") <= limit:
                return ExceptionResponse(code, ExcCodes.ILLEGAL_VALUE)
        elif len(pdu) != 5:
            return ExceptionResponse(code, ExcCodes.ILLEGAL_VALUE)
        try:
            request = self.decoder.decode(pdu)
        except ModbusIOException:
            return ExceptionResponse(code, ExcCodes.ILLEGAL_VALUE)
        request.dev_id = unit
        try:
            return await request.datastore_update(self.context, unit)
        except Exception:
            logging.exception("Modbus TCP request failed")
            return ExceptionResponse(code, ExcCodes.DEVICE_FAILURE)

    def _point(self, unit: int, area: Area, offset: int):
        point = self.context.points.get((unit, area, offset))
        if point is None:
            raise ValueError("点位不存在")
        return point

    def read_current(self, unit: int, area: Area, offset: int) -> Value:
        point = self._point(unit, area, offset)
        station = self.context.stations[unit]
        return point.decode(tuple(station[area, address] for address in point.addresses))

    def set_current(self, unit: int, area: Area, offset: int, value: Value):
        point = self._point(unit, area, offset)
        self.context.set_values(unit, area, offset, point.encode(value))

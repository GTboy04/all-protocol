import asyncio

from pymodbus.framer import FramerType

from ...application.contracts import ClientError, ErrorKind
from ..modbus_tcp.client import ModbusTcpClient
from .framer import StrictRtuFramer
from .model import ModbusRtuTcpTarget


class _TracingRtuFramer(StrictRtuFramer):
    def __init__(self, decoder, record):
        super().__init__(decoder)
        self._record = record

    def decode(self, data):
        decoded = super().decode(data)
        consumed = decoded[0]
        self._record(data[:consumed], data[consumed:])
        return decoded


class ModbusRtuTcpClient(ModbusTcpClient):
    framer_type = FramerType.RTU

    def __init__(self, config, events):
        super().__init__(config, events)
        self._lock = asyncio.Lock()
        self._client.ctx.framer = _TracingRtuFramer(self._client.ctx.framer.decoder, self._record_rx)

    def _trace_packet(self, sending, data):
        if sending:
            self._events.packet(True, data)
        return data

    def _record_rx(self, consumed, remaining):
        self._received = True
        self._partial_response = remaining
        if consumed:
            self._events.packet(False, consumed)

    def _matches_response(self, response, device_id):
        return response.dev_id == device_id

    async def connect(self):
        await super().connect()
        self._client.ctx.cancelled_requests.clear()

    @staticmethod
    def _check_target(target):
        if not isinstance(target, ModbusRtuTcpTarget):
            raise ClientError(ErrorKind.INPUT, "需要 Modbus RTU over TCP 点位")

    async def read(self, target):
        self._check_target(target)
        return await super().read(target)

    async def write(self, target, values):
        self._check_target(target)
        await super().write(target, values)

    async def _exchange(self, operation, *args, code, device_id, **kwargs):
        async with self._lock:
            try:
                return await super()._exchange(operation, *args, code=code, device_id=device_id, **kwargs)
            except ClientError as error:
                if error.kind in (ErrorKind.TIMEOUT, ErrorKind.RESPONSE):
                    self._close_ambiguous_connection()
                raise
            except asyncio.CancelledError:
                self._close_ambiguous_connection()
                raise

    def _close_ambiguous_connection(self):
        # A new TCP connection isolates late replies after an RTU exchange fails.
        if self._client.connected:
            self._client.close()
            self._events.disconnected()

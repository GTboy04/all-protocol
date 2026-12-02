import asyncio
from datetime import datetime

from pymodbus.framer import FramerType
from pymodbus.framer.rtu import FramerRTU

from ...application.contracts import ErrorKind
from ..modbus_tcp.server import ServerRequest, TcpServer, _Connection
from ..modbus_tcp.server_adapter import ModbusServerAdapter
from .server_model import RtuTcpServerPlan


class _RtuTcpConnection(_Connection):
    incomplete_frame = "残缺的 RTU over TCP 报文"

    def __init__(self, server):
        super().__init__(server)
        self._request_lock = asyncio.Lock()

    def data_received(self, data: bytes):
        if self.rejecting:
            return
        data = self.recv_buffer + data
        cursor = 0
        while len(data) - cursor >= 2:
            prefix = data[cursor:cursor + 256]
            try:
                size = self.server.decoder.calculateRtuFrameSize(prefix)
            except IndexError:
                break  # A variable-length function needs more header bytes.
            if not 4 <= size <= 256 or prefix[1] >= 0x80:
                self.rejecting = True
                self._track(self._process_frame(prefix, invalid_length=True))
                break
            if len(prefix) < size:
                break
            self._track(self._process_frame(prefix[:size]))
            cursor += size
        self.recv_buffer = b"" if self.rejecting else data[cursor:]

    async def _process_frame(self, frame: bytes, *, invalid_length=False):
        # RTU has no transaction ID. Keep responses in request order on each connection.
        async with self._request_lock:
            if self.transport is None:
                return
            if invalid_length:
                result = "无法确定 RTU 请求帧长度"
            elif not FramerRTU.check_CRC(frame[:-2], int.from_bytes(frame[-2:], "big")):
                result = "RTU CRC 错误"
            else:
                # Match the serial simulator: broadcast and foreign station IDs are silent.
                if frame[0] in self.server.context.stations:
                    await self._process(frame, rtu=True)
                return
            self.server.record(ServerRequest(datetime.now(), self._peer(), None, None, None, None,
                                             result, frame, error=ErrorKind.RESPONSE))
            if invalid_length:
                self.close()


class RtuTcpServer(TcpServer):
    framer_type = FramerType.RTU

    def callback_new_connection(self):
        return _RtuTcpConnection(self)


class RtuTcpServerAdapter(ModbusServerAdapter):
    plan_type = RtuTcpServerPlan
    server_type = RtuTcpServer

import asyncio
import socket

import pytest
from pymodbus.framer.rtu import FramerRTU

from all_protocol.adapters.modbus_rtu.model import ModbusRtuTcpTarget
from all_protocol.adapters.modbus_rtu.server_model import RtuTcpServerPlan
from all_protocol.adapters.modbus_rtu.tcp_client import ModbusRtuTcpClient
from all_protocol.adapters.modbus_tcp.model import Area, ModbusTcpConfig
from all_protocol.adapters.modbus_tcp.server_model import ModbusServerTarget, ServerPoint, Station
from all_protocol.application.packet_decoder import decode_packet
from all_protocol.application.contracts import (
    ClientError, ClientEvents, Command, ErrorKind, JournalEntry, ProtocolRegistration, VerificationOptions,
    VerificationStatus,
)
from all_protocol.application.server_contracts import ListenerState, RequestMetadata
from all_protocol.application.server_session import ServerSession
from all_protocol.application.session import Session
from all_protocol.project import ProjectWorkspace, project_simulators
from all_protocol.server_protocols import SERVER_PROTOCOLS
from all_protocol.storage import RtuServerStorage, RtuTcpServerStorage, ServerStorage


def rtu(body):
    data = bytes.fromhex(body)
    return data + FramerRTU.compute_CRC(data).to_bytes(2, "big")


def test_rtu_over_tcp_wire_protocol():
    async def exercise():
        events = []
        registration = next(item.registration for item in SERVER_PROTOCOLS
                            if item.registration.key == "modbus-rtu-tcp")
        session = ServerSession(events.append, registration)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        plan = RtuTcpServerPlan(port=port, stations=(
            Station(1).add_points(Area.HR, 0, 2, 42),
            Station(247).add_points(Area.HR, 0, 1, 99),
        ))
        await session.start(plan)
        assert events[-1].payload.state == ListenerState.LISTENING
        reader, writer = await asyncio.open_connection(plan.host, plan.port)
        try:
            async def check(tx, rx):
                writer.write(tx)
                await writer.drain()
                assert await asyncio.wait_for(reader.readexactly(len(rx)), 2) == rx

            read = bytes.fromhex("01 03 00 00 00 01 84 0A")
            reply = rtu("01 03 02 00 2A")
            await check(read, reply)
            request = events[-1].payload
            assert isinstance(request, RequestMetadata)
            assert events[-1].protocol == "modbus-rtu-tcp"
            assert request.peer.startswith("127.0.0.1:")
            assert (request.rx, request.tx) == (read, reply)
            fields = decode_packet("modbus-rtu-tcp", request.rx, request=True)
            assert [field.name for field in fields[0].children][-1] == "CRC"

            write = rtu("01 10 00 00 00 02 04 00 11 00 22")
            writer.write(write[:6])
            await writer.drain()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(reader.read(1), 0.03)
            assert await session.read_current(ModbusServerTarget(1, Area.HR, 0)) == 42
            await check(write[6:] + read + rtu("F7 03 00 00 00 01"),
                        rtu("01 10 00 00 00 02") + rtu("01 03 02 00 11") + rtu("F7 03 02 00 63"))
            assert await session.read_current(ModbusServerTarget(1, Area.HR, 1)) == 34

            single_write = rtu("01 06 00 00 00 33")
            bad_crc = single_write[:-1] + bytes([single_write[-1] ^ 1])
            await check(bad_crc + rtu("00 06 00 00 00 00") + rtu("02 03 00 00 00 01") + read,
                        rtu("01 03 02 00 11"))
            assert any(isinstance(event.payload, RequestMetadata) and
                       event.payload.result == "RTU CRC 错误" and event.payload.rx == bad_crc for event in events)
            await check(single_write, single_write)
            await check(rtu("01 03 00 FF 00 01"), rtu("01 83 02"))
            await check(rtu("01 16 00 00 FF FF 00 00"), rtu("01 96 01"))

            await session.stop()
            assert await asyncio.wait_for(reader.read(), 2) == b""
        finally:
            writer.close()
            await writer.wait_closed()
            await session.stop()

        await session.start(plan)
        client_events = []
        client = Session(client_events.append)
        config = ModbusTcpConfig(plan.host, plan.port)
        client_protocol = ProtocolRegistration("modbus-rtu-tcp", "RTU over TCP", ModbusRtuTcpClient, True)
        try:
            assert events[-1].payload.state == ListenerState.LISTENING
            await client.connect(client_protocol, config, config.endpoint)
            target = ModbusRtuTcpTarget(1, Area.HR, 0, 1)
            await client.execute(Command(target, (123,), VerificationOptions(0, 0, 0)))
            write, readback = [entry for entry in client_events if isinstance(entry, JournalEntry) and entry.packets]
            assert write.packets == ((True, rtu("01 06 00 00 00 7B")), (False, rtu("01 06 00 00 00 7B")))
            assert readback.packets == ((True, read), (False, rtu("01 03 02 00 7B")))
            assert readback.verification.status == VerificationStatus.MATCH
        finally:
            await client.disconnect()
            await session.stop()

    asyncio.run(exercise())


def test_rtu_tcp_client_reassembles_replies_and_reconnects_after_invalid_crc():
    async def exercise():
        request = rtu("01 03 00 00 00 01")
        foreign = rtu("02 03 02 00 63")
        reply = rtu("01 03 02 00 2A")
        bad_crc = reply[:-1] + bytes([reply[-1] ^ 1])
        finished = asyncio.Event()
        connections = 0

        async def peer(reader, writer):
            nonlocal connections
            connections += 1
            try:
                assert await reader.readexactly(len(request)) == request
                if connections == 1:
                    writer.write(foreign + reply[:3])
                    await writer.drain()
                    await asyncio.sleep(0.02)
                    writer.write(reply[3:])
                    await writer.drain()
                    assert await reader.readexactly(len(request)) == request
                    writer.write(bad_crc)
                    await writer.drain()
                    assert await reader.read() == b""
                    finished.set()
                else:
                    writer.write(reply)
                    await writer.drain()
                    await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(peer, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            packets, disconnected = [], []
            client = ModbusRtuTcpClient(ModbusTcpConfig("127.0.0.1", port, 300),
                                        ClientEvents(lambda *packet: packets.append(packet), lambda: disconnected.append(True)))
            target = ModbusRtuTcpTarget(1, Area.HR, 0, 1)
            try:
                await client.connect()
                assert (await client.read(target))[0].value == 42
                assert packets == [(True, request), (False, foreign), (False, reply)]
                with pytest.raises(ClientError) as failed:
                    await client.read(target)
                assert failed.value.kind == ErrorKind.RESPONSE
                assert packets[-2:] == [(True, request), (False, bad_crc)]
                assert disconnected == [True]
                await asyncio.wait_for(finished.wait(), 2)
                with pytest.raises(ClientError) as offline:
                    await client.read(target)
                assert offline.value.kind == ErrorKind.DISCONNECTED
                await client.connect()
                assert (await client.read(target))[0].value == 42
            finally:
                await client.close()

    asyncio.run(exercise())


def test_rtu_tcp_plan_storage_and_local_import(tmp_path):
    storage = RtuTcpServerStorage(tmp_path)
    assert storage.load_plan() == RtuTcpServerPlan()
    plan = RtuTcpServerPlan("127.0.0.2", 1702, (Station(1, points=(ServerPoint(Area.HR, 0, 9),)),))
    storage.save_plan(plan)
    assert storage.load_plan() == plan
    assert not ServerStorage(tmp_path).load_plan().stations
    assert not RtuServerStorage(tmp_path).load_plan().stations

    workspace = ProjectWorkspace.from_local("导入 RTU over TCP", tmp_path)
    item = next(item for item in project_simulators(workspace.project) if item.protocol == "modbus-rtu-tcp")
    assert item.plan == plan

    with pytest.raises(ValueError, match="IP"):
        RtuTcpServerPlan(host="localhost").validate()
    with pytest.raises(ValueError, match="端口"):
        RtuTcpServerPlan(port=0).validate()
    with pytest.raises(ValueError, match="站号"):
        RtuTcpServerPlan(stations=(Station(248),)).validate()

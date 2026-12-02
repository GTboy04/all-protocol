"""Measure RTU polling on a virtual cable and OPC UA on localhost, without Qt."""

import asyncio
from collections import Counter
from dataclasses import asdict, dataclass
import socket
from time import perf_counter
from unittest.mock import patch

from asyncua import ua
from pymodbus.framer.rtu import FramerRTU

from all_protocol.adapters.modbus_rtu.client import ModbusRtuClient
from all_protocol.adapters.modbus_rtu.model import ModbusRtuConfig, ModbusRtuTarget
from all_protocol.adapters.modbus_rtu.server_adapter import RtuServerAdapter
from all_protocol.adapters.modbus_rtu.server_model import RtuServerPlan
from all_protocol.adapters.modbus_tcp.model import Area
from all_protocol.adapters.modbus_tcp.server_model import Station
from all_protocol.adapters.opcua.client import OpcUaClient
from all_protocol.adapters.opcua.model import OpcUaConfig, UaTarget, UaType
from all_protocol.adapters.opcua.server_adapter import UaServerAdapter
from all_protocol.adapters.opcua.server_model import SIMULATOR_NAMESPACE, UaServerPlan, UaServerPoint
from all_protocol.application.contracts import (
    Command, ConnectionState, OperationRejected, ProtocolRegistration, SubscriptionHealth, TableReadUpdate,
)
from all_protocol.application.schedule_metrics import CycleTiming, ScheduleMetrics, WorkTiming
from all_protocol.application.server_contracts import ServerCallbacks
from all_protocol.application.session import Session
from benchmarks.records import Records
from benchmarks.run import distribution, resources, run_cli, summarize
from benchmarks.serial_cable import SerialCable


RTU = ProtocolRegistration("modbus-rtu", "Modbus RTU", ModbusRtuClient, True)
UA = ProtocolRegistration("opcua", "OPC UA", OpcUaClient, True)
SOURCE_PERIOD_SECONDS = .25
QUEUE_SIZE = 10


@dataclass(frozen=True)
class ProtocolWorkload:
    name: str
    mode: str
    points: int
    interval_ms: int
    stations: int = 1

    def __post_init__(self):
        if self.mode not in ("rtu", "ua-poll", "ua-subscribe"):
            raise ValueError("Unknown protocol workload mode")
        for name, low, high in (("points", 1, 1000), ("interval_ms", 200, 30000), ("stations", 1, 64)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid protocol workload field: {name}")
        if self.mode != "rtu" and self.stations != 1:
            raise ValueError("Only RTU supports multiple stations per link")


class RtuFrames:
    def __init__(self, capacity, request_port):
        self.records = Records(capacity)
        self.request_port = request_port
        self.pending = None
        self.window_start = None
        self.pending_at_start = False
        self.counts = Counter()

    def __call__(self, port, data):
        at = perf_counter()
        sending = port == self.request_port
        is_valid = len(data) >= 5 and FramerRTU.check_CRC(data[:-2], int.from_bytes(data[-2:], "big"))
        previous = self.pending
        if sending:
            self.pending = (at, data[:2])
        else:
            self.pending = None
        if self.window_start is None:
            return
        self.counts["requests" if sending else "responses"] += 1
        if not is_valid:
            self.counts["invalid_crc_or_length"] += 1
        matched = not sending and previous is not None and previous[1] == data[:2]
        if sending and previous is not None:
            self.counts["requests_before_previous_response"] += 1
        if not sending and not matched:
            self.counts["unmatched_responses"] += 1
        self.records.add({"at": at, "direction": "request" if sending else "response",
                          "frame": data.hex(), "valid_crc": is_valid,
                          "request_at": previous[0] if matched else None})

    def start(self, at):
        self.pending_at_start = self.pending is not None
        self.window_start = at

    def report(self, config):
        raw = self.records.export()
        station_round_trips = {}
        for item in raw["records"]:
            request_at = item["request_at"]
            if item["valid_crc"] and request_at is not None and request_at >= self.window_start:
                unit = int(item["frame"][:2], 16)
                station_round_trips.setdefault(unit, []).append((item["at"] - request_at) * 1000)
        return {"baudrate": config.baudrate, "parity": config.parity, "stopbits": config.stopbits,
                "silent_interval_ms": config.silent_interval * 1000, "counts": dict(self.counts),
                "pending_at_start": self.pending_at_start, "pending_at_end": self.pending is not None, "frames": raw,
                "request_to_response_write_ms": distribution(
                    value for values in station_round_trips.values() for value in values),
                "station_request_to_response_write_ms": {
                    str(unit): distribution(values) for unit, values in sorted(station_round_trips.items())}}


class Observation:
    def __init__(self, case, capacity):
        self.case = case
        self.metrics = ScheduleMetrics(capacity)
        self.notifications = Records(capacity)
        self.health_updates = Records(capacity)
        self.source_updates = Records(capacity)
        self.counts = Counter()
        self.points_by_table = Counter()
        self.rejections = Counter()
        self.start = None
        self.latest_health = None
        self.subscriptions = None
        self.source_value = 0

    def emit(self, event):
        if isinstance(event, SubscriptionHealth):
            previous, self.latest_health = self.latest_health, event
            if self.start is None:
                return
            new_publish = event.last_publish_at is not None and (
                previous is None or event.last_publish_at != previous.last_publish_at)
            state_changed = previous is None or previous.alive != event.alive
            if new_publish or state_changed:
                has_data = (event.last_notification_at is not None and
                            (previous is None or event.last_notification_at != previous.last_notification_at))
                self.counts["publishes"] += int(new_publish)
                self.counts["publishes_without_data"] += int(new_publish and not has_data)
                self.counts["health_losses"] += int(state_changed and not event.alive)
                self.health_updates.add({"at": perf_counter(), "alive": event.alive, "new_publish": new_publish,
                                         "has_data": has_data, "detail": event.detail})
            return
        if self.start is None:
            return
        if isinstance(event, OperationRejected):
            self.rejections[event.detail] += 1
        if not isinstance(event, TableReadUpdate):
            return
        update = event.update
        notification = update.entry.function == "DataChangeNotification"
        point, = update.points or (None,)
        index = int(event.point_id)
        if point is None:
            self.counts["failed_point_updates"] += 1
        else:
            if self.case.mode == "rtu":
                valid = type(point.value) is int and point.value == update.command.target.unit_id
            else:
                valid = type(point.value) is int and point.metadata is not None and point.metadata.quality == "Good"
                valid = valid and (point.value == index if index else 0 <= point.value <= self.source_value)
            self.counts["unexpected_samples"] += int(not valid)
            if valid:
                self.points_by_table[event.table_id] += 1
        if notification:
            self.counts["notifications"] += int(point is not None)
            self.counts["overflow_flags"] += int(bool(point and point.metadata and point.metadata.status_code & 0x80))
            self.notifications.add({"at": perf_counter(), "point": index, "value": point.value if point else None,
                                    "status": point.metadata.status_code if point and point.metadata else None})
        elif self.case.mode == "ua-poll" and index == 0 and point is not None:
            self.notifications.add({"at": perf_counter(), "point": index, "value": point.value,
                                    "status": point.metadata.status_code if point.metadata else None})

    def report(self, state):
        raw = self.metrics.snapshot()
        records = tuple(r for r in raw if (r.ready_at if isinstance(r, WorkTiming) else
                        r.due_at if isinstance(r, CycleTiming) else r.started_at) >= self.start)
        return {"schedule": {"summary": summarize(records, window_start=self.start),
                             "recorded": dict(self.metrics.recorded), "overwritten": dict(self.metrics.overwritten),
                             "boundary_records_excluded": len(raw) - len(records),
                             "records": [{"kind": type(r).__name__, **asdict(r)} for r in raw]},
                "connection_at_end": str(state.connection), "polling_groups_at_end": state.polling_groups,
                "subscription_groups_at_end": state.subscription_groups, "event_counts": dict(self.counts),
                "good_point_updates_by_table": dict(self.points_by_table), "operation_rejections": dict(self.rejections)}

    def ua_report(self, duration):
        health = None
        if self.case.mode == "ua-subscribe" and self.latest_health is not None:
            health = asdict(self.latest_health)
            for key in ("last_publish_at", "last_notification_at"):
                if health[key] is not None:
                    health[key] = health[key].isoformat()
        publishes = self.health_updates.export()
        ticks = [item["at"] for item in publishes["records"] if item["new_publish"]]
        source = self.source_updates.export()
        samples = self.notifications.export()
        sent = {item["value"]: item["at"] for item in source["records"]}
        first_receipt = {}
        for item in samples["records"]:
            if item["point"] == 0 and item["status"] == 0 and item["value"] in sent:
                first_receipt.setdefault(item["value"], item["at"])
        return {"subscription": self.subscriptions, "health_at_end": health,
                "source_period_seconds": SOURCE_PERIOD_SECONDS, "source_stop_offset_seconds": duration / 2,
                "source_updates": source, "received_samples": samples,
                "source_to_sample_ms": distribution((at - sent[value]) * 1000 for value, at in first_receipt.items()),
                "publish_and_health": publishes,
                "publish_interval_ms": distribution((right - left) * 1000 for left, right in zip(ticks, ticks[1:]))}


async def update_source(node, observation, duration):
    cutoff = observation.start + duration / 2
    next_at = observation.start + SOURCE_PERIOD_SECONDS
    while next_at < cutoff:
        await asyncio.sleep(max(0, next_at - perf_counter()))
        if perf_counter() >= cutoff:
            break
        observation.source_value += 1
        at = perf_counter()
        await node.write_value(ua.Variant(observation.source_value, ua.VariantType.Int32))
        observation.source_updates.add({"at": at, "completed_at": perf_counter(), "value": observation.source_value})
        next_at = perf_counter() + SOURCE_PERIOD_SECONDS


async def measure_link(case, server, registration, config, groups, observation, *, warmup, duration, frames=None):
    session = Session(observation.emit, clock=perf_counter, schedule_metrics=observation.metrics)
    source = None
    initial_resources = resources()
    try:
        await server.bind()
        await session.connect(registration, config, config.endpoint)
        if session._state.connection != ConnectionState.ONLINE:
            raise RuntimeError(f"Could not connect to {config.endpoint}")
        for name, commands in groups.items():
            if case.mode == "ua-subscribe":
                started = await session.start_table_subscription(name, commands, case.interval_ms, QUEUE_SIZE)
                if started:
                    subscription = session._subscriptions[name][1]
                    observation.subscriptions = {
                        "requested_publishing_ms": case.interval_ms, "requested_sampling_ms": case.interval_ms,
                        "requested_queue_size": QUEUE_SIZE, "revised_publishing_ms": subscription.publishing_ms,
                        "revised_items": [{"sampling_ms": interval, "queue_size": size}
                                          for interval, size in subscription.items.values()],
                        "max_silence_ms": subscription.max_silence_ms,
                    }
            else:
                started = await session.start_table_polling(name, commands, case.interval_ms)
            if not started:
                raise RuntimeError(f"Could not start {case.mode} group {name}")
        node = None
        if case.mode != "rtu":
            index = await server.server.get_namespace_index(SIMULATOR_NAMESPACE)
            node = server.server.get_node(groups["ua"][0][1].target.node_id(index))
        await asyncio.sleep(warmup)
        observation.metrics.reset()
        before = resources()
        start = observation.start = perf_counter()
        if frames is not None:
            frames.start(start)
        if node is not None:
            source = asyncio.create_task(update_source(node, observation, duration))
        await asyncio.sleep(duration)
        end = perf_counter()
        if source is not None:
            if not source.done():
                raise RuntimeError("UA source did not finish before the quiet window closed")
            source.result()
        after = resources()
        result = {"workload": asdict(case), "endpoint": config.endpoint, "warmup_seconds": warmup,
                  "requested_seconds": duration, "actual_seconds": end - start, "window_start": start,
                  "window_end": end, "clock": "time.perf_counter (monotonic seconds, process-local)",
                  "resources_initial": initial_resources, "resources_before": before, "resources_after": after,
                  **observation.report(session._state)}
        if frames is not None:
            result["rtu"] = frames.report(config)
        else:
            result["ua"] = observation.ua_report(duration)
    finally:
        observation.start = None
        if frames is not None:
            frames.window_start = None
        if source is not None:
            if not source.done():
                source.cancel()
            await asyncio.gather(source, return_exceptions=True)
        close_start = perf_counter()
        try:
            await session.disconnect()
        finally:
            await server.shutdown()
    result["cleanup_seconds"] = perf_counter() - close_start
    result["resources_closed"] = resources()
    return result


async def measure(case, *, warmup, duration, capacity=100000):
    observation = Observation(case, capacity)
    callbacks = ServerCallbacks(lambda *_: None, lambda _: None)
    if case.mode == "rtu":
        config = ModbusRtuConfig(serial_port="COM101")
        units = range(1, case.stations + 1)
        plan = RtuServerPlan(serial_port="COM102", stations=tuple(
            Station(unit).add_points(Area.HR, 0, case.points, unit) for unit in units))
        groups = {f"station-{unit}": tuple((str(i), Command(ModbusRtuTarget(unit, Area.HR, i, 1)))
                                         for i in range(case.points)) for unit in units}
        frames = RtuFrames(capacity, config.endpoint)
        cable = SerialCable(config.endpoint, plan.endpoint, frames)
        with patch("serial.serial_for_url", cable.open):
            result = await measure_link(case, RtuServerAdapter(plan, callbacks), RTU, config, groups, observation,
                                        warmup=warmup, duration=duration, frames=frames)
        result["rtu"]["ports_closed"] = len(cable.ports) == 2 and all(not p.is_open for p in cable.ports.values())
        result["scope"] = "In-memory serial cable, real PyModbus RTU framing and scheduler, single link"
        result["limitations"] = ["Baud rate sets adapter timers; cable copies complete writes without wire time",
                                 "Request-to-response write measures a virtual frame pair, not device round trip",
                                 "A pending request at the window end can close during teardown"]
        return result

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    targets = tuple(UaTarget(SIMULATOR_NAMESPACE, "s", f"Node{i}", UaType.Int32) for i in range(case.points))
    plan = UaServerPlan(port=port, points=tuple(UaServerPoint(target, i) for i, target in enumerate(targets)),
                        security="None/None")
    config = OpcUaConfig(plan.endpoint, "None/None", timeout_ms=5000)
    server = UaServerAdapter(plan, callbacks)
    server.validate_plan()
    result = await measure_link(case, server, UA, config,
                                {"ua": tuple((str(i), Command(target)) for i, target in enumerate(targets))},
                                observation, warmup=warmup, duration=duration)
    result["scope"] = "Same-process asyncua client and AllProtocol loopback UA simulator"
    result["limitations"] = ["Source changes one Int32 node in the first half; remaining nodes stay constant",
                             "Event counts use callback arrival; initial notifications can cross warmup",
                             "Source latency is computed only for retained matching values",
                             "Publish events without data can include protocol status messages"]
    return result


if __name__ == "__main__":
    run_cli("protocol_workloads.json", ProtocolWorkload, measure, __doc__)

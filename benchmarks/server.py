"""Measure real server I/O/writer threads and Qt delivery, without windows."""

import argparse
import asyncio
from collections import Counter
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import errno
from functools import partial
import json
import math
from pathlib import Path
import socket
import sqlite3
import struct
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import perf_counter, sleep

from PySide6.QtCore import QCoreApplication, QEvent, QTimer

from all_protocol.adapters.modbus_tcp.server_adapter import ModbusServerAdapter
from all_protocol.adapters.modbus_tcp.server_model import ServerPlan, Station
from all_protocol.adapters.modbus_tcp.model import Area
from all_protocol.application.server_contracts import ListenerState, ServerRegistration
from all_protocol.application.server_session import ServerSession
from all_protocol.storage import ServerStorage
from all_protocol.ui.server_io_bridge import ServerIoBridge
from benchmarks.records import Records
from benchmarks.run import distribution, environment, resources


REGISTRATION = ServerRegistration("modbus-tcp", "Modbus TCP", ModbusServerAdapter, frozenset())


@dataclass(frozen=True)
class ServerWorkload:
    name: str
    instances: int
    fault: str = "none"
    pending_limit: int = 4096
    request_delay_ms: int = 20
    points: int = 100

    def __post_init__(self):
        for field, low, high in (("instances", 1, 64), ("pending_limit", 1, 4096),
                                 ("request_delay_ms", 0, 30000), ("points", 1, 125)):
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid server workload field: {field}")
        if self.fault not in ("none", "blocked", "locked", "disk"):
            raise ValueError("Unknown storage fault")


class StorageProbe:
    """Inject failures only into a disposable benchmark database."""

    def __init__(self, storage, fault, append_gate=None):
        self.storage, self.fault = storage, fault
        self.append_gate = append_gate if append_gate is not None else nullcontext()
        self.active, self.entered, self.release = Event(), Event(), Event()
        self.release.set()

    def append_events(self, events):
        with self.append_gate:
            if self.active.is_set():
                self.entered.set()
                if self.fault == "blocked":
                    self.release.wait()
                elif self.fault == "disk":
                    raise OSError(errno.ENOSPC, "Benchmark injected disk full")
            return self.storage.append_events(events)

    def activate(self):
        self.release.clear()
        self.active.set()

    def recover(self):
        self.active.clear()
        self.release.set()


def pump_until(app, condition, timeout):
    deadline = perf_counter() + timeout
    while not condition():
        if perf_counter() >= deadline:
            raise TimeoutError("Benchmark worker did not finish within its budget")
        app.processEvents()
        sleep(.001)
    app.processEvents()


def submit(bridge, operation):
    # S0 observes the existing bridge; returning submission handles is S1 work.
    return asyncio.run_coroutine_threadsafe(operation, bridge._loop)


def lock_database(path, app, append_gate, probes):
    # Prevent a batch that already passed the probe from entering SQLite
    # between BEGIN IMMEDIATE and activation of the fault.
    deadline = perf_counter() + 5
    while not append_gate.acquire(timeout=.002):
        if perf_counter() >= deadline:
            raise TimeoutError("Journal append did not finish before the database lock probe")
        app.processEvents()
    try:
        connection = sqlite3.connect(path, timeout=0)
        try:
            connection.execute("BEGIN IMMEDIATE")
            for probe in probes:
                probe.activate()
            return connection
        except BaseException:
            connection.close()
            raise
    finally:
        append_gate.release()


async def start_server(session, plan):
    await session.start(plan)
    if session._state != ListenerState.LISTENING:
        raise RuntimeError("Benchmark listener failed to start")


async def traffic(port, case, stop, records):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    number = 0
    try:
        while not stop.is_set():
            started = perf_counter()
            error = ""
            try:
                number = (number + 1) % 65536
                packet = struct.pack(">HHHBBHH", number, 0, 6, 1, 3, 0, case.points)
                writer.write(packet)
                await writer.drain()
                response = await asyncio.wait_for(reader.readexactly(9 + 2 * case.points), 3)
                expected = struct.pack(">HHHBBB", number, 0, 3 + 2 * case.points, 1, 3, 2 * case.points)
                if response != expected + b"\x00\x07" * case.points:
                    raise ValueError("Unexpected Modbus response")
            except Exception as failure:
                error = f"{type(failure).__name__}: {failure}"
                raise
            finally:
                records.add({"started_at": started, "completed_at": perf_counter(), "error": error})
            await asyncio.sleep(case.request_delay_ms / 1000)
    finally:
        writer.close()
        await writer.wait_closed()


def measure_servers(case, *, warmup, duration, fault_seconds=2, capacity=100000, app=None):
    """Must run on the Qt application thread. Each instance owns two real threads."""
    app = app or QCoreApplication.instance()
    if app is None:
        raise RuntimeError("Create QCoreApplication before measuring")
    if (not math.isfinite(warmup) or warmup < 0 or not math.isfinite(duration) or duration <= 0
            or not math.isfinite(fault_seconds) or fault_seconds <= 0 or type(capacity) is not int or capacity < 1):
        raise ValueError("Invalid measurement duration or capacity")
    bridges, probes, clients, ports, batches = [], [], [], [], []
    resources_initial = resources()
    setup_start = perf_counter()
    stop = Event()
    lock = None
    append_gate = Lock() if case.fault == "locked" else None
    fault_end = None
    samples, ticks = Records(capacity), Records(capacity)
    replies = [Records(capacity) for _ in range(case.instances)]
    window = [None, None]
    last_tick = [None]
    heartbeat = QTimer()
    heartbeat.setInterval(20)

    def tick():
        now = perf_counter()
        if window[0] is not None and window[1] is None and last_tick[0] is not None:
            ticks.add({"at": now, "gap_ms": (now - last_tick[0]) * 1000})
        last_tick[0] = now

    heartbeat.timeout.connect(tick)
    heartbeat.start()
    with TemporaryDirectory(prefix="allprotocol-server-benchmark-") as directory:
        storage = ServerStorage(Path(directory))
        storage.recent_events()  # Initialize before starting concurrent writers.
        try:
            for index in range(case.instances):
                # The public adapter requires a fixed port. A bind collision
                # after releasing this reservation aborts the run explicitly.
                with socket.socket() as reservation:
                    reservation.bind(("127.0.0.1", 0))
                    port = reservation.getsockname()[1]
                ports.append(port)
                probe = StorageProbe(storage, case.fault, append_gate)
                probes.append(probe)
                bridge = ServerIoBridge(partial(ServerSession, registration=REGISTRATION), ServerSession.stop, probe)
                bridge.PENDING_REQUESTS = case.pending_limit
                bridges.append(bridge)
                observed = Counter()
                batches.append(observed)

                def delivered(batch, observed=observed):
                    observed["batches"] += 1
                    observed["events"] += len(batch.events)
                    observed["clipped_batches"] += int(batch.clipped)
                    if batch.error:
                        observed[batch.error] += 1

                bridge.events.connect(delivered)
                plan = ServerPlan(port=port, stations=(Station(1).add_points(Area.HR, 0, case.points, 7),))
                future = submit(bridge, start_server(bridge.session, plan))
                pump_until(app, future.done, 10)
                future.result()
                clients.append(submit(bridge, traffic(port, case, stop, replies[index])))
            until = perf_counter() + warmup
            startup_seconds = until - warmup - setup_start
            pump_until(app, lambda: perf_counter() >= until, warmup + 1)
            released = case.fault == "none"
            if case.fault == "locked":
                lock = lock_database(storage.database_path, app, append_gate, probes)
            elif not released:
                for probe in probes:
                    probe.activate()
            before = resources()
            baseline = [asdict(b.journal_snapshot()) for b in bridges]
            window[0] = perf_counter()
            last_tick[0] = window[0]
            fault_start = window[0]
            next_sample = window[0]
            while perf_counter() - window[0] < duration:
                app.processEvents()
                now = perf_counter()
                if not released and now - fault_start >= min(fault_seconds, duration / 2):
                    for probe in probes:
                        probe.recover()
                    if lock is not None:
                        lock.rollback()
                        lock.close()
                        lock = None
                    fault_end = perf_counter()
                    released = True
                if any(f.done() for f in clients):
                    for future in clients:
                        if future.done():
                            future.result()
                    raise RuntimeError("Benchmark traffic stopped unexpectedly")
                if now >= next_sample:
                    samples.add({"at": now, "resources": resources(),
                                 "journals": [asdict(b.journal_snapshot()) for b in bridges]})
                    next_sample = now + .1
                sleep(.001)
            window[1] = perf_counter()
            after = resources()
            at_end = [asdict(b.journal_snapshot()) for b in bridges]
        finally:
            stop.set()
            for probe in probes:
                probe.recover()
            if lock is not None:
                lock.rollback()
                lock.close()
            if case.fault != "none" and fault_end is None:
                fault_end = perf_counter()
            cleanup_start = perf_counter()
            try:
                # Stop producers first, then listeners; all writers drain in parallel.
                pump_until(app, lambda: all(f.done() for f in clients), 5)
            finally:
                for bridge in bridges:
                    bridge.shutdown()
                pump_until(app, lambda: all(not b._thread.is_alive() for b in bridges), 15)
                for bridge in bridges:
                    bridge._deliver()
                    bridge.deleteLater()
                heartbeat.stop()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            cleanup_seconds = perf_counter() - cleanup_start
        for future in clients:
            future.result()
        final = [asdict(b.journal_snapshot()) for b in bridges]
        if any(j["pending"] or j["in_flight"] or j["received"] != j["persisted"] + j["failed"] + j["dropped"] for j in final):
            raise RuntimeError("Journal did not reconcile after shutdown")
        with closing(sqlite3.connect(storage.database_path)) as database:
            persisted_rows = database.execute("SELECT count(*) FROM journal_entries").fetchone()[0]
        exported = []
        for stream in replies:
            raw = stream.export()
            records = [r for r in raw["records"] if window[0] <= r["started_at"] and r["completed_at"] <= window[1]]
            exported.append({**raw, "window_count": len(records), "failed": sum(bool(r["error"]) for r in records),
                             "response_ms": distribution((r["completed_at"] - r["started_at"]) * 1000 for r in records)})
        return {"workload": asdict(case), "warmup_seconds": warmup, "requested_seconds": duration,
                "actual_seconds": window[1] - window[0], "window_start": window[0], "window_end": window[1],
                "clock": "time.perf_counter (process-local seconds)", "ports": ports,
                "fault": {"kind": case.fault, "started_at": fault_start if case.fault != "none" else None,
                          "recovered_at": fault_end if case.fault != "none" else None,
                          "writer_entered": [p.entered.is_set() for p in probes]},
                "resources_initial": resources_initial, "startup_seconds": startup_seconds,
                "resources_before": before, "resources_after": after, "resources_closed": resources(),
                "journal_baseline": baseline, "journal_at_end": at_end, "journal_closed": final,
                "journal_rows_after_close": persisted_rows, "delivered": [dict(b) for b in batches],
                "samples": samples.export(), "qt_ticks": ticks.export(),
                "qt_tick_gap_ms": distribution(r["gap_ms"] for r in ticks.export()["records"]),
                "clients": exported, "cleanup_seconds": cleanup_seconds,
                "threads_closed": all(not b._thread.is_alive() and not b._writer.is_alive() for b in bridges),
                "scope": "Real Modbus listeners, per-instance I/O and journal threads, shared disposable SQLite, Qt event loop; no widgets",
                "limitations": ["Qt timer gaps measure event-loop scheduling, not interactive GUI feedback",
                                "Disk-full is an injected ENOSPC exception; database locking is real",
                                "Journal counters are lifetime totals, including warmup and shutdown",
                                "Persisted counts include rows later removed by normal log rotation",
                                "Latency summaries cover retained whole-window responses only",
                                "Polling queue snapshots can miss transient peaks; journal high water is exact",
                                "The storage fault is released before shutdown; stuck-writer deadlines are S2 work"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append")
    parser.add_argument("--warmup", type=float, default=120)
    parser.add_argument("--duration", type=float, default=600)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--fault-seconds", type=float, default=2)
    parser.add_argument("--capacity", type=int, default=100000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (not math.isfinite(args.warmup) or args.warmup < 0 or not math.isfinite(args.duration) or args.duration <= 0
            or not math.isfinite(args.fault_seconds) or args.fault_seconds <= 0 or args.repeat < 1 or args.capacity < 1):
        parser.error("Invalid duration, repeat, fault duration or capacity")
    configs = json.loads(Path(__file__).with_name("server_workloads.json").read_text(encoding="utf-8"))
    cases = [ServerWorkload(**item) for item in configs["cases"] if not args.case or item["name"] in args.case]
    if not cases or set(args.case or ()) - {case.name for case in cases}:
        parser.error("Unknown case")
    app = QCoreApplication.instance() or QCoreApplication([])
    report = {"schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
              "environment": environment(), "runs": [], "status": "running"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)

    def save():
        temporary = args.output.with_suffix(args.output.suffix + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(args.output)

    try:
        for case in cases:
            for repeat in range(args.repeat):
                run = measure_servers(case, warmup=args.warmup, duration=args.duration,
                                      fault_seconds=args.fault_seconds, capacity=args.capacity, app=app)
                run["repeat"] = repeat + 1
                report["runs"].append(run)
                save()
                print(f"{case.name} #{repeat + 1}: {sum(c['window_count'] for c in run['clients'])} responses, "
                      f"{sum(j['dropped'] for j in run['journal_closed'])} dropped logs, "
                      f"{sum(j['failed'] for j in run['journal_closed'])} failed logs", flush=True)
        report["status"] = "complete"
    except BaseException as error:
        report["status"] = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        save()


if __name__ == "__main__":
    main()

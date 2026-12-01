"""Run fixed Modbus TCP workloads without Qt; export bounded raw measurements."""

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import subprocess
import threading
from time import monotonic, perf_counter, process_time

from all_protocol.adapters.modbus_tcp.client import ModbusTcpClient
from all_protocol.adapters.modbus_tcp.model import Area, ModbusTarget, ModbusTcpConfig
from all_protocol.adapters.modbus_tcp.server import TcpServer
from all_protocol.adapters.modbus_tcp.server_model import ServerPlan, Station
from all_protocol.application.contracts import Command, ConnectionState, OperationRejected, ProtocolRegistration
from all_protocol.application.faults import FaultAction, FaultInjector, FaultRule
from all_protocol.application.schedule_metrics import CycleTiming, ProtocolTiming, ScheduleMetrics, WorkTiming
from all_protocol.application.scheduling import table_work
from all_protocol.application.session import Session


ROOT = Path(__file__).resolve().parents[1]
REGISTRATION = ProtocolRegistration("modbus-tcp", "Modbus TCP", ModbusTcpClient, True)


@dataclass(frozen=True)
class Workload:
    name: str
    devices: int
    points: int
    interval_ms: int
    slow_ms: int = 0
    manual_interval_ms: int = 0
    timeout_ms: int = 3000

    def __post_init__(self):
        for field, low, high in (("devices", 1, 64), ("points", 1, 5000), ("interval_ms", 200, 30000),
                                 ("slow_ms", 0, 60000), ("manual_interval_ms", 0, 30000),
                                 ("timeout_ms", 100, 30000)):
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"Invalid workload field: {field}")


def distribution(values):
    values = sorted(values)
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    return {"count": len(values), "p50": values[math.ceil(len(values) * .5) - 1],
            "p95": values[math.ceil(len(values) * .95) - 1], "max": values[-1]}


def summarize(records, *, window_start=0):
    work = [r for r in records if isinstance(r, WorkTiming)]
    protocol = [r for r in records if isinstance(r, ProtocolTiming)]
    cycles = [r for r in records if isinstance(r, CycleTiming)]
    return {
        "selection_wait_ms": distribution((r.selected_at - r.ready_at) * 1000 for r in work),
        "manual_wait_ms": distribution((r.selected_at - r.ready_at) * 1000 for r in work if not r.group),
        "protocol_ms": distribution((r.completed_at - r.started_at) * 1000 for r in protocol),
        "cycle_execution_ms": distribution((r.completed_at - r.started_at) * 1000 for r in cycles),
        "cycle_interval_ms": distribution((r.completed_at - r.previous_completed_at) * 1000
                                          for r in cycles if r.previous_completed_at is not None
                                          and r.previous_completed_at >= window_start),
        "skipped_cycles": sum(r.skipped for r in cycles),
        "failed_requests": sum(r.error is not None for r in protocol),
        "cancelled_requests": sum(r.cancelled for r in protocol),
        "timeouts": sum(r.error == "请求超时" for r in protocol),
        "completed_points": sum(r.points for r in work if r.successful),
    }


def resources():
    result = {"process_cpu_seconds": process_time(), "python_threads": threading.active_count()}
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Memory(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        handle = kernel.GetCurrentProcess()
        memory = Memory()
        memory.cb = ctypes.sizeof(memory)
        query = kernel.K32GetProcessMemoryInfo
        query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD]
        if query(handle, ctypes.byref(memory), memory.cb):
            result.update(working_set_bytes=memory.WorkingSetSize, peak_working_set_bytes=memory.PeakWorkingSetSize)
        count = wintypes.DWORD()
        kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        if kernel.GetProcessHandleCount(handle, ctypes.byref(count)):
            result["handles"] = count.value
    return result


def environment():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()

    ram = None
    if os.name == "nt":
        try:
            ram = int(subprocess.check_output(["powershell", "-NoProfile", "-Command",
                      "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"], text=True, timeout=15).strip())
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
    return {"os": platform.platform(), "python": platform.python_version(),
            "cpu": platform.processor(), "logical_cpus": os.cpu_count(), "physical_memory_bytes": ram,
            "commit": git("rev-parse", "HEAD"), "branch": git("branch", "--show-current"),
            "working_tree": git("status", "--short"),
            "lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
            "source_sha256": {str(path.relative_to(ROOT)).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
                              for base in (ROOT / "src", ROOT / "benchmarks") for path in sorted(base.rglob("*"))
                              if path.suffix in (".py", ".json")},
            "dependencies": {name: version(name) for name in ("pymodbus", "PySide6-Essentials", "asyncua", "pyserial")}}


async def measure(case, *, warmup, duration, capacity=100000):
    sessions, servers, faults, metrics, manual_tasks, rejections = [], [], [], [], [], []
    commands = tuple((str(i), Command(ModbusTarget(1, Area.HR, i, 1))) for i in range(case.points))
    merged = len(table_work("points", commands))
    station = Station(1).add_points(Area.HR, 0, case.points, 7)

    async def manual(session):
        while True:
            await session.execute(Command(ModbusTarget(1, Area.HR, 0, 1), (7,)))
            await asyncio.sleep(case.manual_interval_ms / 1000)

    try:
        for index in range(case.devices):
            fault = FaultInjector(monotonic, lambda _: None)
            faults.append(fault)
            # Port zero is reserved for this harness; bind atomically without a
            # close/reopen race. User-facing plans still require a fixed port.
            server = TcpServer(ServerPlan(port=0, stations=(station,)), lambda _: None, lambda _: None, fault.claim)
            servers.append(server)
            await server.bind()
            port = server.transport.sockets[0].getsockname()[1]
            if index == 0 and case.slow_ms:
                fault.configure(FaultRule(FaultAction.DELAY, count=10000, delay_ms=case.slow_ms))
            metric = ScheduleMetrics(capacity)
            metrics.append(metric)
            rejected = Counter()
            rejections.append(rejected)

            def emit(event, rejected=rejected):
                if isinstance(event, OperationRejected):
                    rejected[event.detail] += 1

            session = Session(emit, clock=perf_counter, schedule_metrics=metric)
            sessions.append(session)
            config = ModbusTcpConfig("127.0.0.1", port, case.timeout_ms)
            await session.connect(REGISTRATION, config, config.endpoint)
            if session._state.connection != ConnectionState.ONLINE:
                raise RuntimeError(f"Local simulator connection failed: device {index}")
            await session.start_table_polling("points", commands, case.interval_ms)
            if case.manual_interval_ms:
                manual_tasks.append(asyncio.create_task(manual(session)))
        await asyncio.sleep(warmup)
        for metric in metrics:
            metric.reset()
        for rejected in rejections:
            rejected.clear()
        before = resources()
        start = perf_counter()
        await asyncio.sleep(duration)
        end = perf_counter()
        after = resources()
        for task in manual_tasks:
            if task.done():
                task.result()  # Surface unexpected background failures.
                raise RuntimeError("Manual workload stopped unexpectedly")
        devices = []
        for index, metric in enumerate(metrics):
            # Keep only whole operations inside the measurement window. Warmup
            # crossings and stop-induced cancellations are not timing samples.
            raw = metric.snapshot()
            records = tuple(r for r in raw if (r.ready_at if isinstance(r, WorkTiming) else
                            r.due_at if isinstance(r, CycleTiming) else r.started_at) >= start)
            devices.append({"device": index, "summary": summarize(records, window_start=start),
                            "connection_at_end": str(sessions[index]._state.connection),
                            "polling_groups_at_end": sessions[index]._state.polling_groups,
                            "operation_rejections": dict(rejections[index]),
                            "recorded": dict(metric.recorded), "overwritten": dict(metric.overwritten),
                            "boundary_records_excluded": len(raw) - len(records),
                            "records": [{"kind": type(r).__name__, **asdict(r)} for r in raw]})
        return {"workload": asdict(case), "warmup_seconds": warmup, "requested_seconds": duration,
                "actual_seconds": end - start, "window_start": start, "window_end": end,
                "clock": "time.perf_counter (monotonic seconds, process-local)",
                "merge": {"before": case.points, "after": merged, "ratio": case.points / merged},
                "resources_before": before, "resources_after": after, "devices": devices,
                "scope": "Headless, same-process loopback TCP; no GUI or history writer",
                "limitations": ["Whole-record window filtering; incomplete cycles are not included",
                                "Resource snapshots are not peak sampling; peak RSS is process lifetime",
                                "manual_interval_ms is a delay after completion, not a fixed arrival rate",
                                "Raw records include window crossings; summary excludes them"]}
    finally:
        for task in manual_tasks:
            task.cancel()
        await asyncio.gather(*manual_tasks, return_exceptions=True)
        # Every resource gets a cleanup attempt, even if another one fails.
        for fault in faults:
            fault.configure(None)
        outcomes = await asyncio.gather(*(s.disconnect() for s in sessions), return_exceptions=True)
        outcomes += await asyncio.gather(*(s.shutdown() for s in servers), return_exceptions=True)
        errors = [r for r in outcomes if isinstance(r, BaseException)]
        if errors:
            raise BaseExceptionGroup("Benchmark cleanup failed", errors)


def run_cli(workload_file, workload_type, measure, description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--case", action="append", help="Repeat to select cases; default: all")
    parser.add_argument("--warmup", type=float, default=120)
    parser.add_argument("--duration", type=float, default=600)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--capacity", type=int, default=100000)
    parser.add_argument("--output", type=Path, required=True, help="New JSON file; existing files are refused")
    args = parser.parse_args()
    if not math.isfinite(args.warmup) or args.warmup < 0 or not math.isfinite(args.duration) or args.duration <= 0:
        parser.error("warmup must be finite and >= 0; duration must be finite and > 0")
    if args.repeat < 1 or args.capacity < 1:
        parser.error("repeat and capacity must be positive")
    configs = json.loads(Path(__file__).with_name(workload_file).read_text(encoding="utf-8"))
    cases = [workload_type(**item) for item in configs["cases"] if not args.case or item["name"] in args.case]
    if not cases or set(args.case or ()) - {case.name for case in cases}:
        parser.error("unknown case")
    report = {"schema_version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
              "environment": environment(), "runs": [], "status": "running"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Reserve the path before running; preserve completed runs if interrupted.
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    def save():
        temporary = args.output.with_suffix(args.output.suffix + ".tmp")
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(args.output)

    try:
        for case in cases:
            for repeat in range(args.repeat):
                run = asyncio.run(measure(case, warmup=args.warmup, duration=args.duration, capacity=args.capacity))
                run["repeat"] = repeat + 1
                report["runs"].append(run)
                save()
                print(f"{case.name} #{repeat + 1}: measurement saved", flush=True)
        report["status"] = "complete"
    except BaseException as error:
        report["status"] = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        save()


def main():
    run_cli("workloads.json", Workload, measure, __doc__)


if __name__ == "__main__":
    main()

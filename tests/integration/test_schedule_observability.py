import asyncio

import pytest

from all_protocol.application.contracts import ClientError, Command, ErrorKind, Point, ProtocolRegistration
from all_protocol.application.schedule_metrics import ProtocolTiming, ScheduleMetrics, WorkTiming
from all_protocol.application.session import Session
from benchmarks.run import Workload, measure


@pytest.mark.parametrize("outcome", ["success", "timeout", "cancel"])
def test_protocol_boundary_excludes_event_delivery_and_records_failures(outcome):
    async def run():
        now = [0.0]
        reading = asyncio.Event()
        metrics = ScheduleMetrics()

        class Client:
            async def connect(self):
                pass

            async def close(self):
                pass

            def function(self, command):
                return "read"

            async def read(self, target):
                now[0] += .125
                if outcome == "timeout":
                    raise ClientError(ErrorKind.TIMEOUT, "test timeout")
                if outcome == "cancel":
                    reading.set()
                    await asyncio.Event().wait()
                return (Point("0", "value", 7),)

        def emit(_):
            now[0] += .5  # GUI delivery or other synchronous consumers are slow.

        session = Session(emit, clock=lambda: now[0], schedule_metrics=metrics)
        await session.connect(ProtocolRegistration("fake", "Fake", lambda *_: Client()), None, "fake")
        metrics.reset()
        try:
            task = asyncio.create_task(session.execute(Command(NoneTarget())))
            if outcome == "cancel":
                await asyncio.wait_for(reading.wait(), 1)
                await session.disconnect()
                await asyncio.gather(task, return_exceptions=True)
            else:
                assert bool(await task) is (outcome == "success")
        finally:
            await session.disconnect()
        protocols = [r for r in metrics.snapshot() if isinstance(r, ProtocolTiming)]
        assert len(protocols) == 1
        protocol = protocols[0]
        if outcome != "cancel":
            assert protocol.completed_at - protocol.started_at == .125
        else:
            # Disconnect emits state while the adapter is still awaiting I/O;
            # that elapsed time belongs to the in-flight request.
            assert protocol.completed_at - protocol.started_at >= .125
        assert protocol.cancelled is (outcome == "cancel")
        assert protocol.error == (None if outcome == "success" else
                                  str(ErrorKind.TIMEOUT if outcome == "timeout" else ErrorKind.DISCONNECTED))
        work = next(r for r in metrics.snapshot() if isinstance(r, WorkTiming))
        assert work.completed_at - work.selected_at > .125
    asyncio.run(run())


class NoneTarget:
    label = "test"


def test_loopback_benchmark_has_raw_records_no_qt_or_open_listener():
    async def run():
        # Two runs exercise teardown and listener rebinding, with no MainWindow.
        for _ in range(2):
            result = await measure(Workload("test", 2, 126, 200), warmup=0, duration=.45)
            assert result["merge"] == {"before": 126, "after": 2, "ratio": 63}
            for device in result["devices"]:
                assert device["summary"]["completed_points"] >= 126
                assert device["summary"]["failed_requests"] == 0
                assert not device["overwritten"]
                assert {r["kind"] for r in device["records"]} == {"ProtocolTiming", "WorkTiming", "CycleTiming"}
            assert not [task for task in asyncio.all_tasks() if task is not asyncio.current_task() and not task.done()]
    asyncio.run(run())

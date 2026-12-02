"""Turns the live device event stream into a recording file.

This sits between the session events and :mod:`all_protocol.application.recording`.
It deliberately does **not** read from ``SampleStore``: the store carries the last
good value forward so a table can keep showing something while a read fails, and
copying that into a recording would claim a device reported 25.0 during a
timeout.  A recording stores what the device actually answered and lets the
quality column say how much to trust it.
"""

from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path

from .contracts import (
    ConnectionState,
    DeviceEvent,
    DeviceRemoved,
    JournalEntry,
    SessionState,
    TableReadUpdate,
)
from .recording import (
    GAP_DISCONNECTED,
    GAP_POLL_STOPPED,
    RecordingWriter,
    snapshot_for,
)
from .sampling import Quality, Sample

_QUALITY_BY_ERROR = {
    "请求超时": Quality.TIMEOUT,
    "连接中断": Quality.DISCONNECTED,
}


def producer_name() -> str:
    """Identify what wrote the file, without importing the UI package."""
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return f"AllProtocol {version('all-protocol')}"
        except PackageNotFoundError:
            return "AllProtocol 开发版"
    except Exception:  # noqa: BLE001 - identification must never block recording
        return "AllProtocol"


class Recorder:
    """Records every device's samples, gaps and operator actions into one file."""

    def __init__(self, path: str | Path, *, note: str = "", now: datetime | None = None,
                 producer: str | None = None):
        self._writer = RecordingWriter(path, producer=producer or producer_name(), note=note, now=now)
        self._states: dict[str, SessionState] = {}
        self._revision: dict[str, int] = {}

    @property
    def path(self) -> Path:
        return self._writer.path

    @property
    def written(self) -> int:
        return self._writer.written

    @property
    def dropped(self) -> int:
        return self._writer.dropped

    def on_failure(self, listener) -> None:
        self._writer.on_failure(listener)

    # -- device lifecycle -------------------------------------------------

    def watch(self, device_id: str, name: str, protocol: str, endpoint: str, tables,
              *, state: SessionState | None = None, reason: str | None = None) -> int:
        """Declare a device and start its gap bookkeeping from its current state.

        Safe to call on every refresh: the writer only records a new revision
        when the snapshot actually changed.
        """
        revision = self._writer.declare(device_id, name, protocol, endpoint,
                                        snapshot_for(tables), reason=reason)
        if state is not None:
            self._apply_state(device_id, state, initial=True)
        return revision

    def forget(self, device_id: str) -> None:
        self._writer.close_gap(device_id)
        self._writer.mark(device_id, "移除设备", "录制期间设备被移除")
        self._states.pop(device_id, None)

    # -- event stream -----------------------------------------------------

    def observe(self, event: DeviceEvent) -> None:
        """Record one device event. Safe for bound and background devices alike."""
        payload, device_id = event.payload, event.device_id
        if isinstance(payload, DeviceRemoved):
            self.forget(device_id)
            return
        if isinstance(payload, TableReadUpdate):
            self._record_sample(device_id, payload)
            return
        if isinstance(payload, SessionState):
            self._apply_state(device_id, payload)
            return
        if isinstance(payload, JournalEntry):
            self._record_journal(device_id, payload)

    def mark(self, device_id: str, kind: str, detail: str = "") -> None:
        self._writer.mark(device_id, kind, detail)

    def stop(self, reason: str = "用户停止") -> None:
        self._writer.stop(reason)

    def close(self) -> None:
        self._writer.close()

    def flush(self, timeout: float = 10.0) -> bool:
        return self._writer.flush(timeout)

    # -- internals --------------------------------------------------------

    def _record_sample(self, device_id: str, event: TableReadUpdate) -> None:
        update = event.update
        points = update.points
        single = points[0] if points is not None and len(points) == 1 else None
        value = single.value if single is not None else None
        if isinstance(value, float) and not math.isfinite(value):
            value = None
        metadata = single.metadata if single is not None else None
        error = update.entry.error
        quality = _QUALITY_BY_ERROR.get(str(error) if error is not None else "", Quality.PROTOCOL)
        detail = update.entry.detail
        if error is None and single is None:
            quality, detail = Quality.PROTOCOL, detail or "响应未包含有效标量"
        elif metadata is not None:
            quality = Quality.GOOD if metadata.quality == "Good" else (
                Quality.UNCERTAIN if metadata.quality == "Uncertain" else Quality.BAD)
            detail = detail or metadata.summary
        elif error is None:
            quality = Quality.GOOD
        self._writer.sample(
            device_id, event.table_id, event.point_id,
            Sample(
                event.point_id,
                raw_value=value,
                sampled_at=update.entry.time,
                quality=quality,
                request_id=update.entry.request_id,
                generation=update.generation,
                detail=detail,
                metadata=metadata,
            ),
        )

    def _apply_state(self, device_id: str, state: SessionState, *, initial: bool = False) -> None:
        previous = self._states.get(device_id)
        self._states[device_id] = state
        online = state.connection == ConnectionState.ONLINE
        was_online = previous.connection == ConnectionState.ONLINE if previous is not None else None
        if initial:
            if not online:
                self._writer.open_gap(device_id, GAP_DISCONNECTED)
            return
        if was_online and not online:
            self._writer.open_gap(device_id, GAP_DISCONNECTED)
            return
        if was_online is False and online:
            self._writer.close_gap(device_id)
            self._writer.mark(device_id, "连接", state.endpoint)
        if online and previous is not None and previous.polling and not state.polling:
            self._writer.open_gap(device_id, GAP_POLL_STOPPED)
        elif online and previous is not None and not previous.polling and state.polling:
            self._writer.close_gap(device_id)

    def _record_journal(self, device_id: str, entry: JournalEntry) -> None:
        if entry.verification is not None:
            self._writer.mark(device_id, "回读核对", f"{entry.verification.status} · {entry.detail}".strip(" ·"))
        elif entry.write is not None:
            detail = entry.detail or entry.outcome
            self._writer.mark(device_id, "写入", f"{entry.target} · {entry.write.status} · {detail}")
        elif entry.error is not None and entry.operation != "读取":
            # Polled read failures are already samples carrying their quality;
            # marking each one would add a row per point per cycle. Failures of
            # connection and other operations have no sample to land in.
            self._writer.mark(device_id, "异常", f"{entry.operation} · {entry.detail or entry.outcome}")

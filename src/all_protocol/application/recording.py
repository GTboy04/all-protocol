"""Portable recording files: what each point produced, and why anything is missing.

A recording is a standalone SQLite file, not part of the project database, so it
can be handed to somebody else and read without this application.  The format is
documented in ``docs/recording-format.md``; the two decisions worth repeating
here are:

* A **gap** means no sample row exists at all.  A failed read still produces a
  row, carrying its quality (``超时``, ``协议失败``, ...).  Conflating the two
  makes "the device answered with an error" indistinguishable from "nothing was
  recorded", and turns a disconnect into a fake zero in a trend.
* Time is stored twice: ``at_us`` for ordering and range queries, ``at`` for
  display and delivery.  A naive timestamp is interpreted as local time for
  ``at_us`` while ``at`` keeps the original string - evidence is not rewritten.

Writes go through a bounded queue drained by a worker thread, because recording
is a high-rate path (16 devices x 100 points x 1 Hz).  A full queue drops rows
and records how many, rather than stalling acquisition.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
import csv
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import Condition, Lock, Thread
from time import monotonic, time
from uuid import uuid4

APPLICATION_ID = 0x41505252  # "APRR"
SCHEMA_VERSION = 1
SUFFIX = ".aprec"

# Gap reasons.  The first three are closed when the condition ends; the last one
# stays open forever, which is the only honest way to express a crash.
GAP_DISCONNECTED = "设备断开"
GAP_POLL_STOPPED = "停止轮询"
GAP_RECORDER_DROPPED = "记录器丢弃"
GAP_UNFINISHED = "程序退出"

_SCHEMA = (
    """CREATE TABLE recording (
        id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, producer TEXT NOT NULL,
        started_at TEXT NOT NULL, started_at_us INTEGER NOT NULL,
        ended_at TEXT, ended_at_us INTEGER, end_reason TEXT,
        note TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE devices (
        device_id TEXT PRIMARY KEY, name TEXT NOT NULL, protocol TEXT NOT NULL,
        endpoint TEXT NOT NULL, revision INTEGER NOT NULL)""",
    """CREATE TABLE revisions (
        device_id TEXT NOT NULL, revision INTEGER NOT NULL,
        at TEXT NOT NULL, at_us INTEGER NOT NULL, reason TEXT NOT NULL, snapshot TEXT NOT NULL,
        PRIMARY KEY (device_id, revision))""",
    """CREATE TABLE samples (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id TEXT NOT NULL, table_id TEXT NOT NULL, point_id TEXT NOT NULL,
        revision INTEGER NOT NULL, at TEXT NOT NULL, at_us INTEGER NOT NULL,
        value TEXT, value_num REAL, quality TEXT NOT NULL,
        request_id INTEGER, generation INTEGER NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT '', metadata TEXT)""",
    "CREATE INDEX samples_point ON samples(device_id, point_id, at_us)",
    "CREATE INDEX samples_table ON samples(device_id, table_id, at_us)",
    """CREATE TABLE gaps (
        id TEXT PRIMARY KEY, device_id TEXT NOT NULL,
        table_id TEXT NOT NULL DEFAULT '', from_us INTEGER NOT NULL, to_us INTEGER,
        reason TEXT NOT NULL, samples_lost INTEGER, known INTEGER NOT NULL DEFAULT 1)""",
    "CREATE INDEX gaps_device ON gaps(device_id, from_us)",
    """CREATE TABLE marks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
        at TEXT NOT NULL, at_us INTEGER NOT NULL, kind TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '')""",
    "CREATE INDEX marks_device ON marks(device_id, at_us)",
)

_INSERT = {
    "devices": "INSERT OR REPLACE INTO devices VALUES (?, ?, ?, ?, ?)",
    "revisions": "INSERT OR REPLACE INTO revisions VALUES (?, ?, ?, ?, ?, ?)",
    "samples": ("INSERT INTO samples (device_id, table_id, point_id, revision, at, at_us, value, "
                "value_num, quality, request_id, generation, detail, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"),
    "gaps": ("INSERT INTO gaps (id, device_id, table_id, from_us, to_us, reason, samples_lost, known) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"),
    # Closed by explicit id, never by timestamp: two gaps opened within the same
    # microsecond would otherwise close each other.
    "gaps_close": "UPDATE gaps SET to_us = ?, known = ? WHERE id = ?",
    "marks": "INSERT INTO marks (device_id, at, at_us, kind, detail) VALUES (?, ?, ?, ?, ?)",
    "ended": "UPDATE recording SET ended_at = ?, ended_at_us = ?, end_reason = ? WHERE id = ?",
}


def utc_us(moment: datetime | None) -> int | None:
    """Epoch microseconds. A naive datetime is read as local time, never guessed."""
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return int(moment.timestamp() * 1_000_000)


def _target_record(target) -> object:
    """Best-effort plain record of a protocol target, for the revision snapshot."""
    if is_dataclass(target) and not isinstance(target, type):
        try:
            return asdict(target)
        except (TypeError, ValueError):
            pass
    return str(target)


def snapshot_for(tables: Iterable, profile=None) -> dict:
    """Build the revision snapshot the format expects from point tables and a profile."""
    tables = tuple(tables)
    snapshot = {
        "profile": {},
        "tables": [
            {
                "id": table.id,
                "name": table.name,
                "interval_ms": table.interval_ms,
                "stale_after_ms": table.stale_after_ms,
                "points": [
                    {
                        "id": point.id,
                        "name": point.name,
                        "unit": point.unit,
                        "scale": point.scale,
                        "offset": point.offset,
                        "precision": point.precision,
                        "target": _target_record(point.target),
                    }
                    for point in table.points
                ],
            }
            for table in tables
        ],
    }
    if profile is not None:
        snapshot["profile"] = {
            "protocol": profile.protocol,
            "endpoint": profile.endpoint,
            "interval_ms": profile.interval_ms,
            "fields": dict(profile.fields),
        }
    return snapshot


def _value_record(value) -> tuple[str | None, float | None]:
    """Store the value twice: JSON for exact type, number for plotting and CSV."""
    if value is None:
        return None, None
    if isinstance(value, float) and not (value == value and abs(value) != float("inf")):
        return None, None  # NaN/inf cannot be JSON; the quality already says why
    number = (1.0 if value else 0.0) if isinstance(value, bool) else (
        float(value) if isinstance(value, (int, float)) else None)
    return json.dumps(value, ensure_ascii=False, allow_nan=False), number


def _metadata_record(metadata) -> str | None:
    if metadata is None:
        return None
    return json.dumps(
        {
            "status_code": metadata.status_code,
            "status_name": metadata.status_name,
            "quality": metadata.quality,
            "source_timestamp": metadata.source_timestamp.isoformat() if metadata.source_timestamp else None,
            "server_timestamp": metadata.server_timestamp.isoformat() if metadata.server_timestamp else None,
        },
        ensure_ascii=False,
    )


def _open_rw(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    # Rollback journal, not WAL: a recording is handed over as one file, and WAL
    # keeps recent commits in a -wal sidecar that would not travel with it.
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA synchronous=NORMAL")
    return connection


def _create_file(path: Path, *, producer: str, note: str, now: datetime) -> str:
    """Create an empty recording file and stamp its header row."""
    recording_id = uuid4().hex
    with closing(_open_rw(path)) as connection, connection:
        for statement in _SCHEMA:
            connection.execute(statement)
        connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        connection.execute(
            "INSERT INTO recording (id, schema_version, producer, started_at, started_at_us, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (recording_id, SCHEMA_VERSION, producer, now.isoformat(), utc_us(now), note),
        )
    return recording_id


class RecordingWriter:
    """Appends samples, gaps and marks to one recording file, off the caller's thread."""

    QUEUE_ROWS = 20_000
    BATCH_ROWS = 500
    BATCH_SECONDS = 0.1

    def __init__(self, path: str | Path, *, producer: str, note: str = "", now: datetime | None = None):
        self.path = Path(path)
        self._lock = Lock()
        self._condition = Condition(self._lock)
        self._pending: deque[tuple[str, tuple]] = deque()
        self._stopping = False
        self._busy = False
        self._written = 0
        self._dropped = 0
        self._failed = 0
        self._dropped_from_us: int | None = None
        self._revisions: dict[str, int] = {}
        self._snapshots: dict[str, str] = {}
        self._rows: dict[str, tuple] = {}
        self._open_gaps: dict[tuple[str, str], str] = {}
        self._listeners: list[Callable[[str], None]] = []
        self._stopped = False

        started = now or datetime.now().astimezone()
        self.recording_id = _create_file(self.path, producer=producer, note=note, now=started)
        self.started_at = started
        self._thread = Thread(target=self._run, name="recording-writer", daemon=True)
        self._thread.start()

    # -- observation -----------------------------------------------------

    def on_failure(self, listener: Callable[[str], None]) -> None:
        """Register a callback for write failures. Called from the writer thread."""
        self._listeners.append(listener)

    @property
    def written(self) -> int:
        return self._written

    @property
    def dropped(self) -> int:
        return self._dropped

    @property
    def failed_writes(self) -> int:
        return self._failed

    @property
    def pending(self) -> int:
        with self._lock:
            return len(self._pending)

    # -- content ---------------------------------------------------------

    def declare(self, device_id: str, name: str, protocol: str, endpoint: str, snapshot: dict,
                *, reason: str | None = None, now: datetime | None = None) -> int:
        """Ensure the device row exists and record a revision when its content changed.

        Idempotent: calling it on every refresh writes nothing until the snapshot
        actually differs, which is what keeps the revision count meaningful.
        """
        encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        moment = now or datetime.now().astimezone()
        row = (device_id, name, protocol, endpoint)
        with self._lock:
            known = device_id in self._revisions
            if known and self._snapshots.get(device_id) == encoded and self._rows.get(device_id) == row:
                # Unchanged: write nothing, so revisions stay meaningful and a
                # per-refresh caller costs no I/O.
                return self._revisions[device_id]
            revision = self._revisions.get(device_id, 0) + 1
            self._revisions[device_id] = revision
            self._snapshots[device_id] = encoded
            self._rows[device_id] = row
            self._push("devices", (*row, revision))
            self._push("revisions", (device_id, revision, moment.isoformat(), utc_us(moment),
                                     reason or ("开始录制" if not known else "配置变更"), encoded))
            return revision

    def sample(self, device_id: str, table_id: str, point_id: str, sample, *, now: datetime | None = None) -> None:
        """Record one produced sample. Failures are samples too, with their quality."""
        moment = sample.sampled_at or now or datetime.now().astimezone()
        encoded, number = _value_record(sample.raw_value)
        with self._lock:
            revision = self._revisions.get(device_id, 0)
            self._push("samples", (
                device_id, table_id, point_id, revision, moment.isoformat(), utc_us(moment),
                encoded, number, str(sample.quality), sample.request_id, sample.generation,
                sample.detail, _metadata_record(sample.metadata),
            ))

    def open_gap(self, device_id: str, reason: str, *, table_id: str = "",
                 now: datetime | None = None, samples_lost: int | None = None) -> str:
        moment = now or datetime.now().astimezone()
        key = (device_id, table_id)
        with self._lock:
            known = self._open_gaps.get(key)
            if known is not None:
                return known
            gap_id = uuid4().hex
            self._open_gaps[key] = gap_id
            self._push("gaps", (gap_id, device_id, table_id, utc_us(moment), None, reason, samples_lost,
                                0 if samples_lost is None else 1), critical=True)
            return gap_id

    def close_gap(self, device_id: str, *, table_id: str = "", now: datetime | None = None) -> None:
        moment = now or datetime.now().astimezone()
        with self._lock:
            gap_id = self._open_gaps.pop((device_id, table_id), None)
            if gap_id is None:
                return
            self._push("gaps_close", (utc_us(moment), 1, gap_id), critical=True)

    def mark(self, device_id: str, kind: str, detail: str = "", *, now: datetime | None = None) -> None:
        moment = now or datetime.now().astimezone()
        with self._lock:
            self._push("marks", (device_id, moment.isoformat(), utc_us(moment), kind, detail))

    def stop(self, reason: str = "用户停止", *, now: datetime | None = None) -> None:
        """Stamp the end of the recording. Without this the file reads as interrupted."""
        moment = now or datetime.now().astimezone()
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._push("ended", (moment.isoformat(), utc_us(moment), reason, self.recording_id),
                       critical=True)

    # -- lifecycle -------------------------------------------------------

    def flush(self, timeout: float = 10.0) -> bool:
        deadline = monotonic() + timeout
        with self._condition:
            while (self._pending or self._busy) and monotonic() < deadline:
                self._condition.wait(0.01)
            return not self._pending and not self._busy

    def close(self) -> None:
        """Drain and stop the worker. Does not stamp an end: that is stop()'s job."""
        with self._condition:
            if not self._stopping:
                self._stopping = True
                self._condition.notify_all()
        self._thread.join()
        self._write_drop_gap()

    def __enter__(self) -> "RecordingWriter":
        return self

    def __exit__(self, *exception) -> None:
        self.close()

    # -- internals -------------------------------------------------------

    def _push(self, table: str, params: tuple, *, critical: bool = False) -> None:
        """Queue one row. Caller holds the lock. Never blocks, never raises.

        ``critical`` rows (the end stamp, gap boundaries) bypass the size cap: a
        graceful stop that gets dropped would make the file read as a crash.
        """
        if self._stopping:
            self._count_drop()
            return
        if not critical and len(self._pending) >= self.QUEUE_ROWS:
            self._count_drop()
            return
        self._pending.append((table, params))
        self._condition.notify()

    def _count_drop(self) -> None:
        self._dropped += 1
        if self._dropped_from_us is None:
            self._dropped_from_us = utc_us(datetime.now().astimezone())

    def _write_drop_gap(self) -> None:
        """Record how much the queue dropped, once, after the drain finished."""
        if not self._dropped or self._dropped_from_us is None:
            return
        try:
            with closing(_open_rw(self.path)) as connection, connection:
                connection.execute(_INSERT["gaps"], (
                    uuid4().hex, "", "", self._dropped_from_us, utc_us(datetime.now().astimezone()),
                    GAP_RECORDER_DROPPED, self._dropped, 1,
                ))
        except sqlite3.Error:
            self._failed += 1
            self._notify("无法记录丢弃事件")

    def _take(self) -> list[tuple[str, tuple]] | None:
        with self._condition:
            while not self._pending and not self._stopping:
                self._condition.wait(self.BATCH_SECONDS)
            if not self._pending:
                return None
            batch = []
            while self._pending and len(batch) < self.BATCH_ROWS:
                batch.append(self._pending.popleft())
            self._busy = True
            return batch

    def _run(self) -> None:
        connection = None
        try:
            connection = _open_rw(self.path)
            while (batch := self._take()) is not None:
                try:
                    self._write(connection, batch)
                except sqlite3.Error as error:
                    self._failed += 1
                    self._notify(f"无法写入录制文件：{error}")
                except Exception:  # noqa: BLE001 - a bad batch must not end the writer
                    self._failed += 1
                    self._notify("录制写入线程遇到未预期错误")
                finally:
                    with self._condition:
                        self._busy = False
                        self._condition.notify_all()
        finally:
            if connection is not None:
                connection.close()

    def _write(self, connection: sqlite3.Connection, batch: list[tuple[str, tuple]]) -> None:
        # Consecutive same-table rows are still batched, but the order between
        # tables is kept: a gap insert must not land after the update closing it.
        runs: list[tuple[str, list[tuple]]] = []
        for table, params in batch:
            if runs and runs[-1][0] == table:
                runs[-1][1].append(params)
            else:
                runs.append((table, [params]))
        try:
            for table, rows in runs:
                connection.executemany(_INSERT[table], rows)
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
        self._written += sum(len(rows) for table, rows in runs if table == "samples")

    def _notify(self, message: str) -> None:
        for listener in self._listeners:
            try:
                listener(message)
            except Exception:  # noqa: BLE001 - a listener must not break the writer
                pass


@dataclass(frozen=True, slots=True)
class RecordingMeta:
    id: str
    schema_version: int
    producer: str
    started_at: str
    started_at_us: int
    ended_at: str | None
    end_reason: str | None
    note: str

    @property
    def interrupted(self) -> bool:
        """True when the file was never closed: the tail of the recording is unknown."""
        return self.ended_at is None


@dataclass(frozen=True, slots=True)
class RecordedDevice:
    device_id: str
    name: str
    protocol: str
    endpoint: str
    revision: int


@dataclass(frozen=True, slots=True)
class Revision:
    device_id: str
    revision: int
    at: str
    at_us: int
    reason: str
    snapshot: dict


@dataclass(frozen=True, slots=True)
class RecordedSample:
    seq: int
    device_id: str
    table_id: str
    point_id: str
    revision: int
    at: str
    at_us: int
    value: object
    quality: str
    request_id: int | None
    generation: int
    detail: str
    metadata: dict | None


@dataclass(frozen=True, slots=True)
class Gap:
    id: str
    device_id: str
    table_id: str
    from_us: int
    to_us: int | None
    reason: str
    samples_lost: int | None
    known: bool

    @property
    def open(self) -> bool:
        return self.to_us is None


@dataclass(frozen=True, slots=True)
class Mark:
    id: int
    device_id: str
    at: str
    at_us: int
    kind: str
    detail: str


class Recording:
    """Read-only view of a recording file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        uri = f"file:{self.path.as_posix()}?mode=ro"
        try:
            self._connection = sqlite3.connect(uri, uri=True, timeout=5)
        except sqlite3.Error as error:
            raise OSError(f"无法打开录制文件：{error}") from error
        self._connection.row_factory = sqlite3.Row
        self._check()

    @classmethod
    def open(cls, path: str | Path) -> "Recording":
        return cls(path)

    def _check(self) -> None:
        try:
            app_id = self._connection.execute("PRAGMA application_id").fetchone()[0]
            version = self._connection.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as error:
            self._connection.close()
            raise ValueError(f"不是可读的 SQLite 文件：{error}") from error
        if app_id != APPLICATION_ID:
            self._connection.close()
            raise ValueError("不是 AllProtocol 录制文件")
        if version != SCHEMA_VERSION:
            self._connection.close()
            raise ValueError(f"录制文件版本 {version} 不受支持（当前 {SCHEMA_VERSION}）")

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> "Recording":
        return self

    def __exit__(self, *exception) -> None:
        self.close()

    @property
    def meta(self) -> RecordingMeta:
        row = self._connection.execute(
            "SELECT id, schema_version, producer, started_at, started_at_us, ended_at, end_reason, note "
            "FROM recording"
        ).fetchone()
        if row is None:
            raise ValueError("录制文件缺少头部记录")
        return RecordingMeta(
            id=row["id"], schema_version=row["schema_version"], producer=row["producer"],
            started_at=row["started_at"], started_at_us=row["started_at_us"],
            ended_at=row["ended_at"], end_reason=row["end_reason"], note=row["note"],
        )

    @property
    def interrupted(self) -> bool:
        return self.meta.interrupted

    def devices(self) -> tuple[RecordedDevice, ...]:
        rows = self._connection.execute(
            "SELECT device_id, name, protocol, endpoint, revision FROM devices ORDER BY name, device_id"
        )
        return tuple(RecordedDevice(*row) for row in rows)

    def revisions(self, device_id: str | None = None) -> tuple[Revision, ...]:
        query = "SELECT device_id, revision, at, at_us, reason, snapshot FROM revisions"
        params: tuple = ()
        if device_id is not None:
            query += " WHERE device_id = ?"
            params = (device_id,)
        rows = self._connection.execute(query + " ORDER BY device_id, revision", params)
        return tuple(
            Revision(row["device_id"], row["revision"], row["at"], row["at_us"], row["reason"],
                     json.loads(row["snapshot"]))
            for row in rows
        )

    def point_names(self, device_id: str | None = None) -> dict[str, str]:
        """Point id to display name, newest revision winning when a point was renamed."""
        names: dict[str, str] = {}
        for revision in reversed(self.revisions(device_id)):
            for table in revision.snapshot.get("tables", ()):
                for point in table.get("points", ()):
                    if point.get("id"):
                        names.setdefault(point["id"], point.get("name") or point["id"])
        return names

    def samples(self, *, device_id: str | None = None, table_id: str | None = None,
                point_id: str | None = None, since_us: int | None = None,
                until_us: int | None = None, quality: str | None = None,
                limit: int | None = None) -> Iterator[RecordedSample]:
        query = ("SELECT seq, device_id, table_id, point_id, revision, at, at_us, value, quality, "
                 "request_id, generation, detail, metadata FROM samples")
        clauses, params = [], []
        for column, value in (("device_id", device_id), ("table_id", table_id), ("point_id", point_id),
                              ("quality", quality)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if since_us is not None:
            clauses.append("at_us >= ?")
            params.append(since_us)
        if until_us is not None:
            clauses.append("at_us <= ?")
            params.append(until_us)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY seq"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        for row in self._connection.execute(query, tuple(params)):
            yield RecordedSample(
                seq=row["seq"], device_id=row["device_id"], table_id=row["table_id"],
                point_id=row["point_id"], revision=row["revision"], at=row["at"], at_us=row["at_us"],
                value=json.loads(row["value"]) if row["value"] is not None else None,
                quality=row["quality"], request_id=row["request_id"], generation=row["generation"],
                detail=row["detail"],
                metadata=json.loads(row["metadata"]) if row["metadata"] is not None else None,
            )

    def gaps(self, device_id: str | None = None) -> tuple[Gap, ...]:
        query = "SELECT id, device_id, table_id, from_us, to_us, reason, samples_lost, known FROM gaps"
        params: tuple = ()
        if device_id is not None:
            query += " WHERE device_id = ?"
            params = (device_id,)
        rows = self._connection.execute(query + " ORDER BY from_us", params)
        return tuple(
            Gap(row["id"], row["device_id"], row["table_id"], row["from_us"], row["to_us"],
                row["reason"], row["samples_lost"], bool(row["known"]))
            for row in rows
        )

    def marks(self, device_id: str | None = None) -> tuple[Mark, ...]:
        query = "SELECT id, device_id, at, at_us, kind, detail FROM marks"
        params: tuple = ()
        if device_id is not None:
            query += " WHERE device_id = ?"
            params = (device_id,)
        rows = self._connection.execute(query + " ORDER BY at_us", params)
        return tuple(Mark(*row) for row in rows)

    def counts(self) -> dict[str, int]:
        tables = ("samples", "gaps", "marks", "revisions", "devices")
        return {
            table: self._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }

    def qualities(self) -> tuple[str, ...]:
        rows = self._connection.execute("SELECT DISTINCT quality FROM samples ORDER BY quality")
        return tuple(row[0] for row in rows)

    def span(self) -> tuple[int, int] | None:
        row = self._connection.execute("SELECT MIN(at_us), MAX(at_us) FROM samples").fetchone()
        return (row[0], row[1]) if row[0] is not None else None

    def export_csv(self, path: str | Path, **filters) -> int:
        """Write samples as UTF-8 with BOM so Excel opens it without a charset dialog."""
        names = self.point_names()
        device_names = {device.device_id: device.name for device in self.devices()}
        rows = 0
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(("时间", "设备", "点表", "点位", "值", "质量", "请求号", "说明"))
            for sample in self.samples(**filters):
                writer.writerow((
                    sample.at,
                    device_names.get(sample.device_id, sample.device_id),
                    sample.table_id,
                    names.get(sample.point_id, sample.point_id),
                    "" if sample.value is None else sample.value,
                    sample.quality,
                    "" if sample.request_id is None else sample.request_id,
                    sample.detail,
                ))
                rows += 1
        return rows
